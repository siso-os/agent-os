/*
 * siso_gh_route.c - Native C11 router that sits in front of `gh`.
 *
 * Reads for an owner listed in the routes file run with a GitHub App token, which has its own
 * hourly limit. Everything else (writes, viewer-dependent reads, unlisted owners, terminals) runs
 * on the caller's own login. If the App call is refused, the same call is run again on the login.
 *
 * Nothing about any owner is built in. Configuration:
 *   $SISO_GH_ROUTES, else $XDG_CONFIG_HOME/siso-stack/gh-routes, else ~/.config/siso-stack/gh-routes
 *     one owner per line: `<owner> [!<skip-glob>]... <command that sets GH_TOKEN and runs "$@">`
 *   $SISO_GH_DOORS (same lookup, gh-doors): repos whose `gh pr merge` must come from a named script
 *   SISO_GH_ROUTE=off|explain: skip routing, or print app/login and run nothing
 *
 * Install as `gh` ahead of the real one on PATH. Zero dependencies beyond POSIX, Linux and macOS:
 *   - Real `gh` discovery on PATH (skipping self and wrapper copies)
 *   - Merge gate for `gh-doors` (Linux /proc ancestor walk + portable ps fallback)
 *   - Guard on what may run with an App token (no merges, no trunk or force pushes)
 *   - Cached App token fast path for `siso-gh-app ... exec` routes (reads gh-app-token.json, no Node)
 *   - In-memory pipe capture with concurrent poll() draining
 *   - SIGHUP/SIGINT/SIGTERM forwarding and exact 128+sig exit codes
 *   - Login fallback on 401/403/404/429/rate-limit/empty-error (preserving 304)
 *   - Single-syscall O_APPEND route counters (a/f/l)
 */

#if defined(__linux__)
#  ifndef _POSIX_C_SOURCE
#    define _POSIX_C_SOURCE 200809L
#  endif
#  ifndef _DEFAULT_SOURCE
#    define _DEFAULT_SOURCE
#  endif
#elif defined(__APPLE__)
#  ifndef _DARWIN_C_SOURCE
#    define _DARWIN_C_SOURCE
#  endif
#else
#  ifndef _POSIX_C_SOURCE
#    define _POSIX_C_SOURCE 200809L
#  endif
#endif

#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <fnmatch.h>
#include <limits.h>
#include <poll.h>
#include <signal.h>
#include <spawn.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#if defined(__APPLE__)
#  include <mach-o/dyld.h>
#endif

extern char **environ;

#if defined(__APPLE__)
#  define SISO_OS_NAME "darwin"
#elif defined(__linux__)
#  define SISO_OS_NAME "linux"
#else
#  define SISO_OS_NAME "unknown"
#endif

#if defined(__aarch64__) || defined(__arm64__)
#  define SISO_ARCH_NAME "arm64"
#elif defined(__x86_64__) || defined(_M_X64)
#  define SISO_ARCH_NAME "x64"
#else
#  define SISO_ARCH_NAME "unknown"
#endif

#define SISO_NATIVE_VERSION "1"
#define TOKEN_MARGIN_MS 300000.0 /* 5 * 60_000 ms, exact match with siso-gh-app.mjs */

/* Embedded marker so two copies of this native binary on PATH never call each other. */
static const char SISO_NATIVE_MARKER[] = "SISO_GH_ROUTE_NATIVE_V1_MARKER";

/* =========================================================================
 * Dynamic byte/string buffer & portable utilities
 * ========================================================================= */

typedef struct {
    char *data;
    size_t len;
    size_t cap;
} StrBuf;

static void sb_init(StrBuf *sb) {
    sb->data = NULL;
    sb->len = 0;
    sb->cap = 0;
}

static void sb_free(StrBuf *sb) {
    free(sb->data);
    sb->data = NULL;
    sb->len = 0;
    sb->cap = 0;
}

static void secure_zero(void *ptr, size_t len) {
    if (!ptr || len == 0) return;
    volatile unsigned char *p = (volatile unsigned char *)ptr;
    while (len--) *p++ = 0;
}

static void sb_secure_free(StrBuf *sb) {
    if (sb->data) secure_zero(sb->data, sb->cap);
    sb_free(sb);
}

static bool sb_reserve(StrBuf *sb, size_t extra) {
    if (extra > SIZE_MAX - sb->len - 1) return false;
    size_t need = sb->len + extra + 1;
    if (need <= sb->cap) return true;
    size_t next = sb->cap ? sb->cap : 256;
    while (next < need) {
        if (next > SIZE_MAX / 2) {
            next = need;
            break;
        }
        next *= 2;
    }
    char *buf = (char *)realloc(sb->data, next);
    if (!buf) return false;
    sb->data = buf;
    sb->cap = next;
    return true;
}

static bool sb_append_mem(StrBuf *sb, const char *src, size_t n) {
    if (!sb_reserve(sb, n)) return false;
    if (n > 0) memcpy(sb->data + sb->len, src, n);
    sb->len += n;
    sb->data[sb->len] = '\0';
    return true;
}

static bool sb_append_str(StrBuf *sb, const char *s) {
    return sb_append_mem(sb, s, strlen(s));
}

static bool sb_append_char(StrBuf *sb, char c) {
    return sb_append_mem(sb, &c, 1);
}

static char *xstrdup_len(const char *s, size_t n) {
    char *out = (char *)malloc(n + 1);
    if (!out) return NULL;
    if (n > 0) memcpy(out, s, n);
    out[n] = '\0';
    return out;
}

static char *xstrdup(const char *s) {
    return xstrdup_len(s, strlen(s));
}

static char *str_lower_dup_len(const char *s, size_t n) {
    char *out = (char *)malloc(n + 1);
    if (!out) return NULL;
    for (size_t i = 0; i < n; i++) {
        out[i] = (char)tolower((unsigned char)s[i]);
    }
    out[n] = '\0';
    return out;
}

static char *str_lower_dup(const char *s) {
    return str_lower_dup_len(s, strlen(s));
}

static bool has_prefix(const char *s, const char *prefix) {
    size_t plen = strlen(prefix);
    return strncmp(s, prefix, plen) == 0;
}

static bool has_suffix(const char *s, const char *suffix) {
    size_t slen = strlen(s);
    size_t suflen = strlen(suffix);
    if (suflen > slen) return false;
    return memcmp(s + (slen - suflen), suffix, suflen) == 0;
}

static bool mem_contains_exact(const char *hay, size_t hlen, const char *needle) {
    size_t nlen = strlen(needle);
    if (nlen == 0) return true;
    if (nlen > hlen) return false;
    for (size_t i = 0; i <= hlen - nlen; i++) {
        if (hay[i] == needle[0] && memcmp(hay + i, needle, nlen) == 0) return true;
    }
    return false;
}

static bool mem_contains_ci(const char *hay, size_t hlen, const char *needle) {
    size_t nlen = strlen(needle);
    if (nlen == 0) return true;
    if (nlen > hlen) return false;
    unsigned char first = (unsigned char)tolower((unsigned char)needle[0]);
    for (size_t i = 0; i <= hlen - nlen; i++) {
        if ((unsigned char)tolower((unsigned char)hay[i]) != first) continue;
        bool ok = true;
        for (size_t j = 1; j < nlen; j++) {
            if ((unsigned char)tolower((unsigned char)hay[i + j]) !=
                (unsigned char)tolower((unsigned char)needle[j])) {
                ok = false;
                break;
            }
        }
        if (ok) return true;
    }
    return false;
}

static bool write_all(int fd, const char *buf, size_t len) {
    size_t off = 0;
    while (off < len) {
        ssize_t n = write(fd, buf + off, len - off);
        if (n < 0) {
            if (errno == EINTR) continue;
            return false;
        }
        if (n == 0) return false;
        off += (size_t)n;
    }
    return true;
}

static bool read_file_limited(const char *path, StrBuf *out, size_t max_bytes) {
    int fd = open(path, O_RDONLY);
    if (fd < 0) return false;
    char tmp[4096];
    for (;;) {
        ssize_t n = read(fd, tmp, sizeof(tmp));
        if (n < 0) {
            if (errno == EINTR) continue;
            close(fd);
            return false;
        }
        if (n == 0) break;
        if (out->len + (size_t)n > max_bytes) {
            close(fd);
            return false;
        }
        if (!sb_append_mem(out, tmp, (size_t)n)) {
            close(fd);
            return false;
        }
    }
    close(fd);
    return true;
}

static const char *env_nonempty(const char *name) {
    const char *v = getenv(name);
    return (v && v[0] != '\0') ? v : NULL;
}

static bool path_join2(StrBuf *out, const char *a, const char *b) {
    sb_init(out);
    if (!a || a[0] == '\0') {
        if (!sb_append_str(out, b)) {
            sb_free(out);
            return false;
        }
        return true;
    }
    if (!sb_append_str(out, a)) {
        sb_free(out);
        return false;
    }
    if (out->len > 0 && out->data[out->len - 1] != '/') {
        if (!sb_append_char(out, '/')) {
            sb_free(out);
            return false;
        }
    }
    while (*b == '/') b++;
    if (!sb_append_str(out, b)) {
        sb_free(out);
        return false;
    }
    return true;
}

static bool expand_home_path(const char *path, StrBuf *out) {
    sb_init(out);
    if (!path) return false;
    const char *home = getenv("HOME");
    if (strcmp(path, "~") == 0) {
        if (!sb_append_str(out, home ? home : "")) {
            sb_free(out);
            return false;
        }
        return true;
    }
    if (path[0] == '~' && path[1] == '/') {
        if (home && home[0] != '\0') {
            if (!sb_append_str(out, home)) {
                sb_free(out);
                return false;
            }
            if (out->len > 0 && out->data[out->len - 1] != '/') {
                if (!sb_append_char(out, '/')) {
                    sb_free(out);
                    return false;
                }
            }
            if (!sb_append_str(out, path + 2)) {
                sb_free(out);
                return false;
            }
            return true;
        }
        if (!sb_append_char(out, '/') || !sb_append_str(out, path + 2)) {
            sb_free(out);
            return false;
        }
        return true;
    }
    if (!sb_append_str(out, path)) {
        sb_free(out);
        return false;
    }
    return true;
}

static bool mkdir_p(const char *dir, mode_t mode) {
    if (!dir || dir[0] == '\0') return false;
    StrBuf tmp;
    sb_init(&tmp);
    if (!sb_append_str(&tmp, dir)) return false;
    while (tmp.len > 1 && tmp.data[tmp.len - 1] == '/') {
        tmp.data[--tmp.len] = '\0';
    }
    for (char *p = tmp.data + 1; *p; p++) {
        if (*p == '/') {
            *p = '\0';
            if (mkdir(tmp.data, mode) != 0 && errno != EEXIST) {
                sb_free(&tmp);
                return false;
            }
            *p = '/';
        }
    }
    bool ok = (mkdir(tmp.data, mode) == 0 || errno == EEXIST);
    sb_free(&tmp);
    return ok;
}

static const char *path_basename_const(const char *p) {
    const char *slash = strrchr(p, '/');
    return slash ? slash + 1 : p;
}

/* =========================================================================
 * Real `gh` discovery on PATH
 * ========================================================================= */

static bool get_self_stat(struct stat *st_out) {
    char self_path[PATH_MAX];
#if defined(__linux__)
    ssize_t n = readlink("/proc/self/exe", self_path, sizeof(self_path) - 1);
    if (n <= 0 || (size_t)n >= sizeof(self_path)) return false;
    self_path[n] = '\0';
    return stat(self_path, st_out) == 0;
#elif defined(__APPLE__)
    uint32_t sz = (uint32_t)sizeof(self_path);
    if (_NSGetExecutablePath(self_path, &sz) != 0) return false;
    return stat(self_path, st_out) == 0;
#else
    (void)self_path;
    (void)st_out;
    return false;
#endif
}

static bool is_gh_route_wrapper_file(const char *path, const struct stat *cand_st,
                                     bool have_self, const struct stat *self_st) {
    if (have_self && cand_st->st_dev == self_st->st_dev && cand_st->st_ino == self_st->st_ino) {
        return true;
    }

    int fd = open(path, O_RDONLY);
    if (fd < 0) return false;

    char head[512];
    ssize_t n = read(fd, head, sizeof(head));
    if (n <= 0) {
        close(fd);
        return false;
    }

    /* Check shell wrapper marker: line 2 matches `# *gh-route:*`. */
    const char *nl1 = (const char *)memchr(head, '\n', (size_t)n);
    if (nl1) {
        const char *l2 = nl1 + 1;
        size_t rem = (size_t)(head + n - l2);
        const char *nl2 = (const char *)memchr(l2, '\n', rem);
        size_t l2_len = nl2 ? (size_t)(nl2 - l2) : rem;
        if (l2_len >= 11 && l2[0] == '#' && l2[1] == ' ' &&
            mem_contains_exact(l2 + 2, l2_len - 2, "gh-route:")) {
            close(fd);
            return true;
        }
    }

    /* Check if this is a copied binary of siso_gh_route (small ELF or Mach-O < 1 MiB). */
    bool maybe_bin = false;
    if (n >= 4 && cand_st->st_size > 0 && cand_st->st_size < (off_t)(1024 * 1024)) {
        const unsigned char *u = (const unsigned char *)head;
        if ((u[0] == 0x7f && u[1] == 'E' && u[2] == 'L' && u[3] == 'F') ||
            (u[0] == 0xcf && u[1] == 0xfa && u[2] == 0xed && u[3] == 0xfe) ||
            (u[0] == 0xfe && u[1] == 0xed && u[2] == 0xfa && u[3] == 0xcf) ||
            (u[0] == 0xca && u[1] == 0xfe && u[2] == 0xba && u[3] == 0xbe)) {
            maybe_bin = true;
        }
    }
    close(fd);

    if (maybe_bin) {
        StrBuf bin;
        sb_init(&bin);
        if (read_file_limited(path, &bin, 1024 * 1024)) {
            /* Construct marker needle dynamically so binary scanning is unambiguous. */
            char needle[64];
            size_t mlen = strlen(SISO_NATIVE_MARKER);
            if (mlen < sizeof(needle)) {
                memcpy(needle, SISO_NATIVE_MARKER, mlen + 1);
                bool hit = mem_contains_exact(bin.data, bin.len, needle);
                sb_free(&bin);
                if (hit) return true;
            } else {
                sb_free(&bin);
            }
        } else {
            sb_free(&bin);
        }
    }
    return false;
}

static bool find_real_gh(StrBuf *out) {
    sb_init(out);
    const char *override = env_nonempty("SISO_REAL_GH");
    if (override) {
        return sb_append_str(out, override);
    }

    const char *path_env = getenv("PATH");
    if (!path_env || path_env[0] == '\0') return false;

    struct stat self_st;
    bool have_self = get_self_stat(&self_st);

    const char *p = path_env;
    while (*p) {
        const char *colon = strchr(p, ':');
        size_t dlen = colon ? (size_t)(colon - p) : strlen(p);
        StrBuf cand;
        sb_init(&cand);
        bool ok = true;
        if (dlen > 0) {
            ok = sb_append_mem(&cand, p, dlen);
            if (ok && cand.data[cand.len - 1] != '/') ok = sb_append_char(&cand, '/');
            if (ok) ok = sb_append_str(&cand, "gh");
        } else {
            ok = sb_append_str(&cand, "/gh");
        }

        if (ok) {
            struct stat st;
            if (stat(cand.data, &st) == 0 && S_ISREG(st.st_mode) && access(cand.data, X_OK) == 0) {
                if (!is_gh_route_wrapper_file(cand.data, &st, have_self, &self_st)) {
                    *out = cand;
                    return true;
                }
            }
        }
        sb_free(&cand);

        if (!colon) break;
        p = colon + 1;
    }
    return false;
}

/* =========================================================================
 * Doors gate (100% parity with siso-gh-route.sh lines 40-121)
 * ========================================================================= */

static bool has_door_trigger(int argc, char **argv) {
    for (int i = 1; i < argc; i++) {
        if (strstr(argv[i], "merge") || strstr(argv[i], "query=@") || strstr(argv[i], "Merge")) {
            return true;
        }
    }
    return false;
}

static bool git_remote_matches_door(const char *door) {
    int pfd[2];
    if (pipe(pfd) != 0) return false;

    posix_spawn_file_actions_t fa;
    posix_spawn_file_actions_init(&fa);
    posix_spawn_file_actions_addopen(&fa, STDIN_FILENO, "/dev/null", O_RDONLY, 0);
    posix_spawn_file_actions_adddup2(&fa, pfd[1], STDOUT_FILENO);
    posix_spawn_file_actions_addopen(&fa, STDERR_FILENO, "/dev/null", O_WRONLY, 0);
    posix_spawn_file_actions_addclose(&fa, pfd[0]);
    posix_spawn_file_actions_addclose(&fa, pfd[1]);

    char *git_argv[] = {
        (char *)"git",
        (char *)"config",
        (char *)"--get-regexp",
        (char *)"^remote\\..*\\.url$",
        NULL
    };
    pid_t pid = -1;
    int rc = posix_spawnp(&pid, "git", &fa, NULL, git_argv, environ);
    posix_spawn_file_actions_destroy(&fa);
    close(pfd[1]);
    if (rc != 0) {
        close(pfd[0]);
        return false;
    }

    StrBuf out;
    sb_init(&out);
    char buf[2048];
    for (;;) {
        ssize_t n = read(pfd[0], buf, sizeof(buf));
        if (n < 0) {
            if (errno == EINTR) continue;
            break;
        }
        if (n == 0) break;
        if (out.len + (size_t)n <= 256 * 1024) {
            if (!sb_append_mem(&out, buf, (size_t)n)) break;
        }
    }
    close(pfd[0]);
    int st = 0;
    while (waitpid(pid, &st, 0) < 0 && errno == EINTR) {}

    bool matched = false;
    size_t dlen = strlen(door);
    if (out.len > 0 && dlen > 0) {
        char *p = out.data;
        char *end = out.data + out.len;
        while (p < end) {
            char *nl = (char *)memchr(p, '\n', (size_t)(end - p));
            size_t llen = nl ? (size_t)(nl - p) : (size_t)(end - p);
            while (llen > 0 && (p[llen - 1] == '\r' || p[llen - 1] == ' ' || p[llen - 1] == '\t')) {
                llen--;
            }
            char *low = str_lower_dup_len(p, llen);
            if (low) {
                size_t l2 = llen;
                if (l2 >= 4 && memcmp(low + l2 - 4, ".git", 4) == 0) {
                    l2 -= 4;
                    low[l2] = '\0';
                }
                if (l2 > dlen && memcmp(low + l2 - dlen, door, dlen) == 0) {
                    char sep = low[l2 - dlen - 1];
                    if (sep == '/' || sep == ':') {
                        free(low);
                        matched = true;
                        break;
                    }
                }
                free(low);
            }
            if (!nl) break;
            p = nl + 1;
        }
    }
    sb_free(&out);
    return matched;
}

static bool merges_into(const char *door, const char *prefix, int argc, char **argv) {
    StrBuf verb;
    sb_init(&verb);
    int words = 0;
    const char *named = NULL;
    const char *number = NULL;
    const char *method = NULL;
    bool write_flag = false;
    const char *api = NULL;
    const char *previous = "";

    for (int i = 1; i < argc; i++) {
        const char *arg = argv[i];
        if (strcmp(previous, "-R") == 0 || strcmp(previous, "--repo") == 0) {
            named = arg;
            previous = "";
            continue;
        }
        if (strcmp(previous, "-X") == 0 || strcmp(previous, "--method") == 0) {
            method = arg;
            previous = "";
            continue;
        }
        previous = arg;

        if (strcmp(arg, "-h") == 0 || strcmp(arg, "--help") == 0 ||
            strcmp(arg, "--disable-auto") == 0) {
            sb_free(&verb);
            return false;
        } else if (has_prefix(arg, "--repo=")) {
            named = arg + 7;
        } else if (arg[0] == '-' && arg[1] == 'R' && arg[2] != '\0') {
            named = arg + 2;
        } else if (has_prefix(arg, "--method=")) {
            method = arg + 9;
        } else if (arg[0] == '-' && arg[1] == 'X' && arg[2] != '\0') {
            method = arg + 2;
        } else if (arg[0] == '-' && arg[1] != '-' && arg[1] != '\0') {
            const char *x = strchr(arg + 1, 'X');
            if (x && x[1] != '\0') {
                method = x + 1;
            } else if (arg[1] == 'f' || arg[1] == 'F') {
                write_flag = true;
            }
        } else if (has_prefix(arg, "--field") || has_prefix(arg, "--raw-field") ||
                   has_prefix(arg, "--input")) {
            write_flag = true;
        } else if (has_prefix(arg, "https://github.com/") && strstr(arg + 19, "/pull/") != NULL) {
            number = arg + 19;
        }

        if (arg[0] != '-') {
            words++;
            if (words <= 2) {
                if (verb.len > 0) sb_append_char(&verb, ' ');
                sb_append_str(&verb, arg);
            }
        }

        const char *rp = strstr(arg, "repos/");
        if (rp) {
            const char *pulls = strstr(rp + 6, "/pulls/");
            if (pulls) {
                size_t alen = strlen(arg);
                const char *after_pulls = pulls + 7;
                if (alen >= 6 && strcmp(arg + alen - 6, "/merge") == 0 &&
                    (arg + alen - 6) >= after_pulls) {
                    api = rp + 6;
                } else if (alen >= 12 && strcmp(arg + alen - 12, "/merge-async") == 0 &&
                           (arg + alen - 12) >= after_pulls) {
                    api = rp + 6;
                }
            }
        }
    }

    const char *v = verb.data ? verb.data : "";
    char *api_named_alloc = NULL;

    if (strcmp(v, "pr merge") == 0) {
        if (number && number[0] != '\0') named = number;
    } else if (strcmp(v, "api graphql") == 0) {
        bool has_mut = false;
        bool has_pref = (prefix[0] == '\0');
        for (int i = 1; i < argc; i++) {
            const char *a = argv[i];
            if (!has_mut && (strstr(a, "mergePullRequest") ||
                             strstr(a, "enablePullRequestAutoMerge") ||
                             strstr(a, "enqueuePullRequest") ||
                             strstr(a, "query=@") ||
                             strstr(a, "--input"))) {
                has_mut = true;
            }
            if (!has_pref && strstr(a, prefix)) {
                has_pref = true;
            }
        }
        sb_free(&verb);
        return has_mut && has_pref;
    } else if (has_prefix(v, "api ")) {
        if (!api || api[0] == '\0') {
            sb_free(&verb);
            return false;
        }
        if (method && strcasecmp(method, "GET") == 0) {
            sb_free(&verb);
            return false;
        }
        if ((!method || method[0] == '\0') && !write_flag) {
            sb_free(&verb);
            return false;
        }
        /* Strip shortest suffix starting with /pulls/ from the right (mirrors shell ${api%/pulls/...}). */
        const char *last_pulls = NULL;
        const char *scan = api;
        while ((scan = strstr(scan, "/pulls/")) != NULL) {
            last_pulls = scan;
            scan += 1;
        }
        if (last_pulls) {
            api_named_alloc = xstrdup_len(api, (size_t)(last_pulls - api));
            named = api_named_alloc;
        } else {
            named = api;
        }
    } else {
        sb_free(&verb);
        return false;
    }
    sb_free(&verb);

    const char *n = named ? named : "";
    if (has_prefix(n, "https://")) n += 8;
    if ((n[0] == 'g' || n[0] == 'G') && n[1] == 'i' && n[2] == 't' &&
        (n[3] == 'h' || n[3] == 'H') && has_prefix(n + 4, "ub.com/")) {
        n += 11;
    }
    if (n[0] == '\0' || n[0] == '{' || n[0] == ':') {
        const char *gh_repo = getenv("GH_REPO");
        n = gh_repo ? gh_repo : "";
    }

    bool res = false;
    if (n[0] != '\0') {
        char *low = str_lower_dup(n);
        if (low) {
            size_t dlen = strlen(door);
            if (strncmp(low, door, dlen) == 0 && (low[dlen] == '\0' || low[dlen] == '/')) {
                res = true;
            }
            free(low);
        }
    } else {
        res = git_remote_matches_door(door);
    }

    free(api_named_alloc);
    return res;
}

static bool match_door_tokens(char **toks, size_t ntoks, const char *script, const char *word) {
    if (ntoks < 3) return false;
    const char *prog = toks[0];
    if (!(strcmp(prog, "node") == 0 || has_suffix(prog, "/node"))) return false;

    StrBuf tail;
    sb_init(&tail);
    if (!sb_append_char(&tail, '/') || !sb_append_str(&tail, script)) {
        sb_free(&tail);
        return false;
    }

    bool matched = false;
    for (size_t k = 1; k + 1 < ntoks; k++) {
        const char *t = toks[k];
        if (t[0] == '-') {
            if (strcmp(t, "-e") == 0 || strcmp(t, "--eval") == 0 ||
                strcmp(t, "-p") == 0 || strcmp(t, "--print") == 0) {
                break;
            }
            continue;
        }
        StrBuf file;
        sb_init(&file);
        if (sb_append_char(&file, '/') && sb_append_str(&file, t)) {
            if (has_suffix(file.data, tail.data) && strcmp(toks[k + 1], word) == 0) {
                matched = true;
            }
        }
        sb_free(&file);
        break;
    }
    sb_free(&tail);
    return matched;
}

#if defined(__linux__)
static bool linux_proc_read_ppid(pid_t pid, pid_t *ppid_out) {
    char path[64];
    int n = snprintf(path, sizeof(path), "/proc/%ld/stat", (long)pid);
    if (n < 0 || (size_t)n >= sizeof(path)) return false;
    StrBuf buf;
    sb_init(&buf);
    if (!read_file_limited(path, &buf, 16384)) {
        sb_free(&buf);
        return false;
    }
    char *rp = strrchr(buf.data, ')');
    if (!rp) {
        sb_free(&buf);
        return false;
    }
    char *p = rp + 1;
    while (*p == ' ') p++;
    if (*p == '\0') {
        sb_free(&buf);
        return false;
    }
    p++; /* skip state char */
    while (*p == ' ') p++;
    char *endp = NULL;
    long val = strtol(p, &endp, 10);
    bool ok = (endp != p && val >= 0);
    if (ok) *ppid_out = (pid_t)val;
    sb_free(&buf);
    return ok;
}

static bool linux_through_door(const char *script, const char *word, bool *proc_available) {
    *proc_available = false;
    pid_t pid = getppid();
    for (int i = 0; i < 64 && pid > 1; i++) {
        pid_t ppid = 0;
        if (!linux_proc_read_ppid(pid, &ppid)) {
            if (i == 0) return false;
            break;
        }
        *proc_available = true;

        char path[64];
        int n = snprintf(path, sizeof(path), "/proc/%ld/cmdline", (long)pid);
        if (n > 0 && (size_t)n < sizeof(path)) {
            StrBuf cmd;
            sb_init(&cmd);
            if (read_file_limited(path, &cmd, 65536) && cmd.len > 0) {
                size_t cap = 16, ntoks = 0;
                char **toks = (char **)malloc(cap * sizeof(char *));
                if (toks) {
                    size_t pos = 0;
                    while (pos < cmd.len) {
                        char *tok = cmd.data + pos;
                        size_t tlen = strnlen(tok, cmd.len - pos);
                        if (tlen > 0) {
                            if (ntoks == cap) {
                                cap *= 2;
                                char **nt = (char **)realloc(toks, cap * sizeof(char *));
                                if (!nt) break;
                                toks = nt;
                            }
                            toks[ntoks++] = tok;
                        }
                        pos += tlen + 1;
                    }
                    bool hit = match_door_tokens(toks, ntoks, script, word);
                    free(toks);
                    sb_free(&cmd);
                    if (hit) return true;
                } else {
                    sb_free(&cmd);
                }
            } else {
                sb_free(&cmd);
            }
        }
        if (ppid == pid) break;
        pid = ppid;
    }
    return false;
}
#endif

typedef struct {
    long pid;
    long ppid;
    char *cmd;
} PsRow;

static bool ps_through_door(const char *script, const char *word) {
    int pfd[2];
    if (pipe(pfd) != 0) return false;

    posix_spawn_file_actions_t fa;
    posix_spawn_file_actions_init(&fa);
    posix_spawn_file_actions_addopen(&fa, STDIN_FILENO, "/dev/null", O_RDONLY, 0);
    posix_spawn_file_actions_adddup2(&fa, pfd[1], STDOUT_FILENO);
    posix_spawn_file_actions_addopen(&fa, STDERR_FILENO, "/dev/null", O_WRONLY, 0);
    posix_spawn_file_actions_addclose(&fa, pfd[0]);
    posix_spawn_file_actions_addclose(&fa, pfd[1]);

    char *ps_argv[] = {
        (char *)"ps",
        (char *)"-A",
        (char *)"-o",
        (char *)"pid=,ppid=,command=",
        NULL
    };
    pid_t pid = -1;
    int rc = posix_spawnp(&pid, "ps", &fa, NULL, ps_argv, environ);
    posix_spawn_file_actions_destroy(&fa);
    close(pfd[1]);
    if (rc != 0) {
        close(pfd[0]);
        return false;
    }

    StrBuf out;
    sb_init(&out);
    char buf[4096];
    for (;;) {
        ssize_t n = read(pfd[0], buf, sizeof(buf));
        if (n < 0) {
            if (errno == EINTR) continue;
            break;
        }
        if (n == 0) break;
        if (out.len + (size_t)n <= 8 * 1024 * 1024) {
            if (!sb_append_mem(&out, buf, (size_t)n)) break;
        }
    }
    close(pfd[0]);
    int st = 0;
    while (waitpid(pid, &st, 0) < 0 && errno == EINTR) {}

    PsRow *rows = NULL;
    size_t nrows = 0, rcap = 0;
    char *p = out.data;
    char *end = out.data ? out.data + out.len : NULL;
    while (p && p < end) {
        char *nl = (char *)memchr(p, '\n', (size_t)(end - p));
        if (nl) *nl = '\0';
        char *s = p;
        while (*s == ' ' || *s == '\t') s++;
        char *e1 = NULL;
        long rpid = strtol(s, &e1, 10);
        if (e1 != s) {
            while (*e1 == ' ' || *e1 == '\t') e1++;
            char *e2 = NULL;
            long rppid = strtol(e1, &e2, 10);
            if (e2 != e1) {
                while (*e2 == ' ' || *e2 == '\t') e2++;
                if (nrows == rcap) {
                    size_t ncap = rcap ? rcap * 2 : 128;
                    PsRow *nr = (PsRow *)realloc(rows, ncap * sizeof(PsRow));
                    if (!nr) break;
                    rows = nr;
                    rcap = ncap;
                }
                rows[nrows].pid = rpid;
                rows[nrows].ppid = rppid;
                rows[nrows].cmd = e2;
                nrows++;
            }
        }
        if (!nl) break;
        p = nl + 1;
    }

    bool matched = false;
    long cur = (long)getppid();
    for (int depth = 0; depth < 64 && cur > 1; depth++) {
        PsRow *found = NULL;
        for (size_t i = 0; i < nrows; i++) {
            if (rows[i].pid == cur) {
                found = &rows[i];
                break;
            }
        }
        if (!found) break;

        /* Split command on spaces, matching awk's split(said[pid], w, " "). */
        char *copy = xstrdup(found->cmd);
        if (copy) {
            size_t cap = 16, ntoks = 0;
            char **toks = (char **)malloc(cap * sizeof(char *));
            if (toks) {
                char *q = copy;
                while (*q) {
                    while (*q == ' ') q++;
                    if (!*q) break;
                    char *start = q;
                    while (*q && *q != ' ') q++;
                    if (*q) *q++ = '\0';
                    if (ntoks == cap) {
                        cap *= 2;
                        char **nt = (char **)realloc(toks, cap * sizeof(char *));
                        if (!nt) break;
                        toks = nt;
                    }
                    toks[ntoks++] = start;
                }
                if (match_door_tokens(toks, ntoks, script, word)) {
                    matched = true;
                }
                free(toks);
            }
            free(copy);
        }
        if (matched || found->ppid == cur) break;
        cur = found->ppid;
    }

    free(rows);
    sb_free(&out);
    return matched;
}

static bool through_door(const char *script, const char *word) {
#if defined(__linux__)
    bool proc_ok = false;
    bool hit = linux_through_door(script, word, &proc_ok);
    if (proc_ok) return hit;
#endif
    return ps_through_door(script, word);
}

static int check_doors(int argc, char **argv) {
    if (!has_door_trigger(argc, argv)) return 0;

    StrBuf doors_path;
    sb_init(&doors_path);
    const char *env_doors = env_nonempty("SISO_GH_DOORS");
    if (env_doors) {
        if (!sb_append_str(&doors_path, env_doors)) return 0;
    } else {
        const char *xdg = env_nonempty("XDG_CONFIG_HOME");
        if (xdg) {
            if (!path_join2(&doors_path, xdg, "siso-stack/gh-doors")) return 0;
        } else {
            const char *home = getenv("HOME");
            if (!path_join2(&doors_path, home ? home : "", ".config/siso-stack/gh-doors")) return 0;
        }
    }

    StrBuf content;
    sb_init(&content);
    if (!read_file_limited(doors_path.data, &content, 1024 * 1024)) {
        sb_free(&doors_path);
        sb_free(&content);
        return 0;
    }
    sb_free(&doors_path);

    char *p = content.data;
    char *end = content.data + content.len;
    while (p && p < end) {
        char *nl = (char *)memchr(p, '\n', (size_t)(end - p));
        if (nl) *nl = '\0';
        char *s = p;
        size_t slen = strlen(s);
        while (slen > 0 && (s[slen - 1] == '\r' || s[slen - 1] == ' ' || s[slen - 1] == '\t')) {
            s[--slen] = '\0';
        }
        while (*s == ' ' || *s == '\t') s++;
        if (*s != '\0' && *s != '#') {
            /* read -r door prefix script word show */
            char *fields[5] = {NULL, NULL, NULL, NULL, NULL};
            int fi = 0;
            while (fi < 4 && *s) {
                fields[fi++] = s;
                while (*s && *s != ' ' && *s != '\t') s++;
                if (*s) *s++ = '\0';
                while (*s == ' ' || *s == '\t') s++;
            }
            fields[4] = s; /* remainder is `show` */
            const char *raw_door = fields[0] ? fields[0] : "";
            const char *prefix = fields[1] ? fields[1] : "";
            const char *script = fields[2] ? fields[2] : "";
            const char *word = fields[3] ? fields[3] : "";
            const char *show = fields[4] ? fields[4] : "";

            char *door = str_lower_dup(raw_door);
            if (door) {
                if (merges_into(door, prefix, argc, argv) && !through_door(script, word)) {
                    fprintf(stderr,
                            "gh: not merged. %s lands only through its own check of today's main: %s\n",
                            door, show);
                    free(door);
                    sb_free(&content);
                    return 1;
                }
                free(door);
            }
        }
        if (!nl) break;
        p = nl + 1;
    }

    sb_free(&content);
    return 0;
}

/* =========================================================================
 * classify() & gh-routes parsing (100% parity with siso-gh-route.sh)
 * ========================================================================= */

static bool claim_owner(StrBuf *owner, const char *value) {
    if (!value) return true;
    const char *p = value;
    while (*p) {
        const char *comma = strchr(p, ',');
        size_t len = comma ? (size_t)(comma - p) : strlen(p);
        const char *slash = (const char *)memchr(p, '/', len);
        size_t olen = slash ? (size_t)(slash - p) : len;

        char *name = str_lower_dup_len(p, olen);
        if (!name) return false;
        if (owner->len > 0 && strcmp(owner->data, name) != 0) {
            free(name);
            return false;
        }
        if (owner->len == 0 && olen > 0) {
            if (!sb_append_str(owner, name)) {
                free(name);
                return false;
            }
        }
        free(name);

        if (!comma) break;
        p = comma + 1;
    }
    return true;
}

static bool classify_repo_flags(StrBuf *owner, bool check_web, int start, int argc, char **argv) {
    const char *previous = "";
    for (int i = start; i < argc; i++) {
        const char *arg = argv[i];
        const char *value = NULL;
        if (strcmp(previous, "-R") == 0 || strcmp(previous, "--repo") == 0) {
            value = arg;
        } else if (has_prefix(arg, "--repo=")) {
            value = arg + 7;
        } else if (arg[0] == '-' && arg[1] == 'R' && arg[2] != '\0') {
            value = arg + 2;
        } else if (has_prefix(arg, "https://github.com/")) {
            value = arg + 19;
        } else if (strcmp(arg, "-w") == 0) {
            if (check_web) return false;
        } else if (arg[0] == '-' && arg[1] != '\0' && arg[1] != 'R' && arg[1] != '-') {
            if (strpbrk(arg + 2, "Rw") != NULL) return false;
        }
        if (value && value[0] != '\0') {
            if (!claim_owner(owner, value)) return false;
        }
        previous = arg;
    }
    return true;
}

static bool rest_subpath_allowed(const char *sub) {
    static const char *const exact_or_prefix[] = {
        "branches", "commits", "issues", "pulls"
    };
    static const char *const prefix_only[] = {
        "actions/", "check-runs/", "check-suites/", "compare/", "contents/", "git/", "statuses/"
    };
    for (size_t i = 0; i < sizeof(exact_or_prefix) / sizeof(exact_or_prefix[0]); i++) {
        size_t len = strlen(exact_or_prefix[i]);
        if (strncmp(sub, exact_or_prefix[i], len) == 0 &&
            (sub[len] == '\0' || sub[len] == '/')) {
            return true;
        }
    }
    for (size_t i = 0; i < sizeof(prefix_only) / sizeof(prefix_only[0]); i++) {
        if (has_prefix(sub, prefix_only[i])) return true;
    }
    return false;
}

static bool classify_rest(StrBuf *owner, int start, int argc, char **argv) {
    const char *method = NULL;
    bool fields = false;
    const char *previous = "";

    for (int i = start; i < argc; i++) {
        const char *arg = argv[i];
        if (strcmp(previous, "-X") == 0 || strcmp(previous, "--method") == 0) {
            method = arg;
        }
        if (has_prefix(arg, "--method=")) {
            method = arg + 9;
        } else if (strcmp(arg, "-f") == 0 || strcmp(arg, "-F") == 0 ||
                   strcmp(arg, "--field") == 0 || has_prefix(arg, "--field=") ||
                   strcmp(arg, "--raw-field") == 0 || has_prefix(arg, "--raw-field=")) {
            fields = true;
        } else if (arg[0] == '-' && (arg[1] == 'X' || arg[1] == 'f' || arg[1] == 'F') &&
                   arg[2] != '\0') {
            return false;
        } else if (arg[0] == '-' && arg[1] != '-' && arg[1] != '\0' &&
                   strpbrk(arg + 2, "XfF") != NULL) {
            return false;
        } else if (has_prefix(arg, "repos/") || has_prefix(arg, "/repos/")) {
            const char *q = strchr(arg, '?');
            size_t plen = q ? (size_t)(q - arg) : strlen(arg);
            const char *p = arg;
            if (plen > 0 && *p == '/') {
                p++;
                plen--;
            }
            if (plen >= 6 && memcmp(p, "repos/", 6) == 0) {
                p += 6;
                plen -= 6;
            }
            char *path = xstrdup_len(p, plen);
            if (!path) return false;
            const char *s1 = strchr(path, '/');
            char *owner_part = xstrdup_len(path, s1 ? (size_t)(s1 - path) : strlen(path));
            bool ok = owner_part && claim_owner(owner, owner_part);
            free(owner_part);
            if (!ok) {
                free(path);
                return false;
            }
            const char *s2 = s1 ? strchr(s1 + 1, '/') : NULL;
            if (!s2 || !rest_subpath_allowed(s2 + 1)) {
                free(path);
                return false;
            }
            free(path);
        }
        previous = arg;
    }

    if (method && method[0] != '\0') {
        return strcasecmp(method, "GET") == 0;
    }
    return !fields;
}

static bool classify_call(int argc, char **argv, StrBuf *owner_out) {
    sb_init(owner_out);
    for (int i = 1; i < argc; i++) {
        const char *arg = argv[i];
        if (strstr(arg, "@me") || strstr(arg, "reviews") || strstr(arg, "Reviews") ||
            strstr(arg, "pending_deployments") || has_suffix(arg, "@-") ||
            strstr(arg, "@/dev/") ||
            strcmp(arg, "--web") == 0 || has_prefix(arg, "--web=") ||
            strcmp(arg, "--watch") == 0 || has_prefix(arg, "--watch=") ||
            strcmp(arg, "--input") == 0 || has_prefix(arg, "--input=") ||
            has_prefix(arg, "--hostname")) {
            return false;
        }
    }

    const char *a1 = (argc > 1) ? argv[1] : "";
    const char *a2 = (argc > 2) ? argv[2] : "";
    int start = (argc > 2) ? 2 : 1; /* mirrors `[ $# -gt 1 ] && shift` */

    if (strcmp(a1, "api") == 0) {
        return classify_rest(owner_out, start, argc, argv);
    }
    if (strcmp(a1, "run") == 0 && strcmp(a2, "list") == 0) {
        return classify_repo_flags(owner_out, false, start, argc, argv);
    }
    if ((strcmp(a1, "run") == 0 && strcmp(a2, "view") == 0) ||
        (strcmp(a1, "pr") == 0 &&
         (strcmp(a2, "view") == 0 || strcmp(a2, "list") == 0 ||
          strcmp(a2, "checks") == 0 || strcmp(a2, "diff") == 0)) ||
        (strcmp(a1, "issue") == 0 &&
         (strcmp(a2, "view") == 0 || strcmp(a2, "list") == 0)) ||
        (strcmp(a1, "workflow") == 0 &&
         (strcmp(a2, "list") == 0 || strcmp(a2, "view") == 0))) {
        return classify_repo_flags(owner_out, true, start, argc, argv);
    }
    if (strcmp(a1, "search") == 0) {
        for (int i = start; i < argc; i++) {
            const char *arg = argv[i];
            if (has_prefix(arg, "--owner") || strstr(arg, "repo:") ||
                strstr(arg, "org:") || strstr(arg, "user:") || strstr(arg, "://")) {
                return false;
            }
        }
        return classify_repo_flags(owner_out, true, start, argc, argv);
    }
    return false;
}

typedef struct {
    char **argv;
    size_t argc;
} RouteCmd;

static void route_cmd_free(RouteCmd *rc) {
    for (size_t i = 0; i < rc->argc; i++) free(rc->argv[i]);
    free(rc->argv);
    rc->argv = NULL;
    rc->argc = 0;
}

static bool pick_route(const char *routes_path, int argc, char **argv, RouteCmd *cmd_out) {
    cmd_out->argv = NULL;
    cmd_out->argc = 0;

    StrBuf owner;
    if (!classify_call(argc, argv, &owner) || owner.len == 0) {
        sb_free(&owner);
        return false;
    }

    StrBuf content;
    sb_init(&content);
    if (!read_file_limited(routes_path, &content, 1024 * 1024)) {
        sb_free(&owner);
        sb_free(&content);
        return false;
    }

    bool found = false;
    char *p = content.data;
    char *end = content.data + content.len;
    while (p && p < end) {
        char *nl = (char *)memchr(p, '\n', (size_t)(end - p));
        if (nl) *nl = '\0';
        char *s = p;
        size_t slen = strlen(s);
        while (slen > 0 && (s[slen - 1] == '\r' || s[slen - 1] == ' ' || s[slen - 1] == '\t')) {
            s[--slen] = '\0';
        }
        while (*s == ' ' || *s == '\t') s++;
        if (*s != '\0' && *s != '#') {
            char *routed = s;
            while (*s && *s != ' ' && *s != '\t') s++;
            if (*s) *s++ = '\0';

            char *rlow = str_lower_dup(routed);
            bool match = (rlow && strcmp(rlow, owner.data) == 0);
            free(rlow);

            if (match) {
                size_t cap = 8;
                cmd_out->argv = (char **)malloc(cap * sizeof(char *));
                if (!cmd_out->argv) break;

                bool skipped = false;
                while (*s) {
                    while (*s == ' ' || *s == '\t') s++;
                    if (!*s) break;
                    char *word = s;
                    while (*s && *s != ' ' && *s != '\t') s++;
                    if (*s) *s++ = '\0';

                    if (cmd_out->argc == 0 && word[0] == '!') {
                        const char *pat = word + 1;
                        for (int i = 1; i < argc; i++) {
                            if (fnmatch(pat, argv[i], 0) == 0) {
                                skipped = true;
                                break;
                            }
                        }
                        if (skipped) break;
                        continue;
                    }

                    StrBuf expanded;
                    if (has_prefix(word, "~/")) {
                        if (!expand_home_path(word, &expanded)) {
                            skipped = true;
                            break;
                        }
                    } else {
                        sb_init(&expanded);
                        if (!sb_append_str(&expanded, word)) {
                            skipped = true;
                            break;
                        }
                    }

                    if (cmd_out->argc == cap) {
                        cap *= 2;
                        char **na = (char **)realloc(cmd_out->argv, cap * sizeof(char *));
                        if (!na) {
                            sb_free(&expanded);
                            skipped = true;
                            break;
                        }
                        cmd_out->argv = na;
                    }
                    cmd_out->argv[cmd_out->argc++] = expanded.data;
                }

                if (skipped || cmd_out->argc == 0) {
                    route_cmd_free(cmd_out);
                } else {
                    found = true;
                }
                break;
            }
        }
        if (!nl) break;
        p = nl + 1;
    }

    sb_free(&owner);
    sb_free(&content);
    return found;
}

/* =========================================================================
 * checkExecGuard() - 100% parity with siso-gh-app.mjs
 * ========================================================================= */

static bool is_feature_ref(const char *ref) {
    if (!ref || ref[0] == '\0') return false;
    size_t len = strlen(ref);
    if (ref[len - 1] == '/') return false;
    for (size_t i = 0; i < len; i++) {
        unsigned char c = (unsigned char)ref[i];
        if (!(isalnum(c) || c == '_' || c == '.' || c == '/' || c == '-')) {
            return false;
        }
    }
    const char *tail = strrchr(ref, '/');
    tail = tail ? tail + 1 : ref;
    if (strcasecmp(tail, "main") == 0 || strcasecmp(tail, "master") == 0 ||
        strcasecmp(tail, "HEAD") == 0) {
        return false;
    }
    return true;
}

static bool guard_check_push(int argc, char **argv, const char **reason) {
    char **operands = (char **)malloc(((size_t)argc + 1) * sizeof(char *));
    if (!operands) {
        *reason = "out of memory";
        return false;
    }
    size_t nops = 0;
    for (int i = 0; i < argc; i++) {
        const char *arg = argv[i];
        if (arg[0] == '-') {
            bool allowed = false;
            if (strcmp(arg, "-d") == 0 ||
                strcmp(arg, "--set-upstream") == 0 ||
                strcmp(arg, "--quiet") == 0 ||
                strcmp(arg, "--verbose") == 0 ||
                strcmp(arg, "--dry-run") == 0 ||
                strcmp(arg, "--porcelain") == 0 ||
                strcmp(arg, "--atomic") == 0 ||
                strcmp(arg, "--progress") == 0 ||
                strcmp(arg, "--delete") == 0) {
                allowed = true;
            } else if (arg[1] != '\0' && arg[1] != '-') {
                allowed = true;
                for (const char *q = arg + 1; *q; q++) {
                    if (*q != 'u' && *q != 'q' && *q != 'v' && *q != 'n') {
                        allowed = false;
                        break;
                    }
                }
            }
            if (!allowed) {
                free(operands);
                *reason = "unsafe or unknown git push option (force and bulk pushes are prohibited)";
                return false;
            }
            continue;
        }
        operands[nops++] = argv[i];
    }

    if (nops < 2) {
        free(operands);
        *reason = "git push needs a remote and an explicit non-trunk refspec";
        return false;
    }

    for (size_t i = 1; i < nops; i++) {
        const char *ref = operands[i];
        if (ref[0] == '+') {
            free(operands);
            *reason = "git push requires non-force destinations outside main/master";
            return false;
        }
        const char *c1 = strchr(ref, ':');
        if (c1 && strchr(c1 + 1, ':') != NULL) {
            free(operands);
            *reason = "git push requires non-force destinations outside main/master";
            return false;
        }
        const char *dst = c1 ? (c1 + 1) : ref;
        if (!is_feature_ref(dst)) {
            free(operands);
            *reason = "git push requires non-force destinations outside main/master";
            return false;
        }
    }
    free(operands);
    return true;
}

static int hex_val(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return 10 + (c - 'a');
    if (c >= 'A' && c <= 'F') return 10 + (c - 'A');
    return -1;
}

static bool percent_decode_path(const char *src, size_t len, StrBuf *out) {
    sb_init(out);
    for (size_t i = 0; i < len; i++) {
        if (src[i] == '%') {
            if (i + 2 >= len) return false;
            int hi = hex_val(src[i + 1]);
            int lo = hex_val(src[i + 2]);
            if (hi < 0 || lo < 0) return false;
            unsigned char byte = (unsigned char)((hi << 4) | lo);
            if (byte == 0) return false;
            if (!sb_append_char(out, (char)byte)) return false;
            i += 2;
        } else {
            if (!sb_append_char(out, src[i])) return false;
        }
    }
    return true;
}

/* Matches Node posix.resolve('/', path) */
static bool posix_resolve_root(const char *path, StrBuf *out) {
    sb_init(out);
    size_t cap = 16, nsegs = 0;
    char **segs = (char **)malloc(cap * sizeof(char *));
    if (!segs) return false;

    const char *p = path;
    while (*p) {
        while (*p == '/') p++;
        if (!*p) break;
        const char *start = p;
        while (*p && *p != '/') p++;
        size_t slen = (size_t)(p - start);
        if (slen == 1 && start[0] == '.') {
            continue;
        }
        if (slen == 2 && start[0] == '.' && start[1] == '.') {
            if (nsegs > 0) {
                free(segs[--nsegs]);
            }
            continue;
        }
        if (nsegs == cap) {
            cap *= 2;
            char **ns = (char **)realloc(segs, cap * sizeof(char *));
            if (!ns) {
                for (size_t i = 0; i < nsegs; i++) free(segs[i]);
                free(segs);
                return false;
            }
            segs = ns;
        }
        segs[nsegs] = xstrdup_len(start, slen);
        if (!segs[nsegs]) {
            for (size_t i = 0; i < nsegs; i++) free(segs[i]);
            free(segs);
            return false;
        }
        nsegs++;
    }

    bool ok = true;
    if (nsegs == 0) {
        ok = sb_append_char(out, '/');
    } else {
        for (size_t i = 0; i < nsegs && ok; i++) {
            ok = sb_append_char(out, '/') && sb_append_str(out, segs[i]);
        }
    }
    for (size_t i = 0; i < nsegs; i++) free(segs[i]);
    free(segs);
    return ok;
}

typedef enum {
    OPT_NONE = 0,
    OPT_BOOL,
    OPT_STRING,
    OPT_FIELD,
    OPT_METHOD,
    OPT_INPUT
} ApiOptKind;

static ApiOptKind lookup_api_long_opt(const char *name) {
    if (strcmp(name, "method") == 0) return OPT_METHOD;
    if (strcmp(name, "field") == 0 || strcmp(name, "raw-field") == 0) return OPT_FIELD;
    if (strcmp(name, "input") == 0) return OPT_INPUT;
    if (strcmp(name, "header") == 0 || strcmp(name, "hostname") == 0 ||
        strcmp(name, "cache") == 0 || strcmp(name, "jq") == 0 ||
        strcmp(name, "template") == 0 || strcmp(name, "preview") == 0) return OPT_STRING;
    if (strcmp(name, "include") == 0 || strcmp(name, "silent") == 0 ||
        strcmp(name, "paginate") == 0 || strcmp(name, "slurp") == 0 ||
        strcmp(name, "verbose") == 0 || strcmp(name, "help") == 0) return OPT_BOOL;
    return OPT_NONE;
}

static ApiOptKind lookup_api_short_opt(char c) {
    switch (c) {
        case 'X': return OPT_METHOD;
        case 'F':
        case 'f': return OPT_FIELD;
        case 'H':
        case 'q':
        case 't':
        case 'p': return OPT_STRING;
        case 'i':
        case 's':
        case 'h': return OPT_BOOL;
        default: return OPT_NONE;
    }
}

static bool explicit_feature_field(char **fields, size_t nfields, bool has_body, const char *key) {
    if (has_body) return false;
    size_t klen = strlen(key);
    const char *matched = NULL;
    size_t count = 0;
    for (size_t i = 0; i < nfields; i++) {
        const char *f = fields[i];
        if (strncasecmp(f, key, klen) == 0 && f[klen] == '=') {
            matched = f;
            count++;
        }
    }
    if (count != 1 || !matched) return false;
    if (strncmp(matched, key, klen) != 0 || matched[klen] != '=') return false;
    return is_feature_ref(matched + klen + 1);
}

static bool match_protected_branch_token(const char *s, size_t *tok_len_out) {
    static const char *const toks[] = {"main", "master", "{branch}", ":branch"};
    for (size_t i = 0; i < sizeof(toks) / sizeof(toks[0]); i++) {
        size_t len = strlen(toks[i]);
        if (strncmp(s, toks[i], len) == 0 && (s[len] == '\0' || s[len] == '/')) {
            if (tok_len_out) *tok_len_out = len;
            return true;
        }
    }
    return false;
}

static bool guard_check_api(int argc, char **argv, const char **reason) {
    const char *method_opt = NULL;
    bool has_input = false;
    const char *positional = NULL;
    int pos_count = 0;

    char **fields = (char **)malloc(((size_t)argc + 1) * sizeof(char *));
    if (!fields) {
        *reason = "cannot determine gh api method and endpoint";
        return false;
    }
    size_t nfields = 0;

    bool opts_done = false;
    bool parse_ok = true;

    for (int i = 0; i < argc && parse_ok; i++) {
        const char *arg = argv[i];
        if (opts_done || arg[0] != '-' || arg[1] == '\0') {
            positional = arg;
            pos_count++;
            continue;
        }
        if (strcmp(arg, "--") == 0) {
            opts_done = true;
            continue;
        }
        if (arg[1] == '-') {
            const char *eq = strchr(arg + 2, '=');
            char *name = eq ? xstrdup_len(arg + 2, (size_t)(eq - (arg + 2))) : xstrdup(arg + 2);
            if (!name) {
                parse_ok = false;
                break;
            }
            ApiOptKind kind = lookup_api_long_opt(name);
            free(name);
            if (kind == OPT_NONE) {
                parse_ok = false;
                break;
            }
            if (kind == OPT_BOOL) {
                if (eq) {
                    parse_ok = false;
                    break;
                }
                continue;
            }
            const char *val = NULL;
            if (eq) {
                val = eq + 1;
            } else {
                if (i + 1 >= argc) {
                    parse_ok = false;
                    break;
                }
                val = argv[++i];
            }
            if (kind == OPT_METHOD) method_opt = val;
            else if (kind == OPT_INPUT) has_input = true;
            else if (kind == OPT_FIELD) fields[nfields++] = (char *)val;
        } else {
            /* Short option or short option bundle */
            for (size_t j = 1; arg[j] != '\0'; j++) {
                ApiOptKind kind = lookup_api_short_opt(arg[j]);
                if (kind == OPT_NONE) {
                    parse_ok = false;
                    break;
                }
                if (kind == OPT_BOOL) continue;
                const char *val = NULL;
                if (arg[j + 1] != '\0') {
                    val = arg + j + 1;
                } else {
                    if (i + 1 >= argc) {
                        parse_ok = false;
                        break;
                    }
                    val = argv[++i];
                }
                if (kind == OPT_METHOD) method_opt = val;
                else if (kind == OPT_INPUT) has_input = true;
                else if (kind == OPT_FIELD) fields[nfields++] = (char *)val;
                break;
            }
        }
    }

    if (!parse_ok || pos_count != 1 || !positional) {
        free(fields);
        *reason = "cannot determine gh api method and endpoint";
        return false;
    }

    /* Strip query/fragment, percent-decode, posix.resolve('/'), lowercase, strip ^.*?/repos/[^/]+/[^/]+/ */
    const char *qf = strpbrk(positional, "?#");
    size_t raw_len = qf ? (size_t)(qf - positional) : strlen(positional);
    StrBuf decoded;
    if (!percent_decode_path(positional, raw_len, &decoded)) {
        sb_free(&decoded);
        free(fields);
        *reason = "cannot determine gh api method and endpoint";
        return false;
    }
    StrBuf resolved;
    if (!posix_resolve_root(decoded.data ? decoded.data : "", &resolved)) {
        sb_free(&decoded);
        sb_free(&resolved);
        free(fields);
        *reason = "cannot determine gh api method and endpoint";
        return false;
    }
    sb_free(&decoded);

    char *lower_ep = str_lower_dup(resolved.data);
    sb_free(&resolved);
    if (!lower_ep) {
        free(fields);
        *reason = "cannot determine gh api method and endpoint";
        return false;
    }

    const char *endpoint = lower_ep;
    const char *rp = strstr(lower_ep, "/repos/");
    if (rp) {
        const char *after_repos = rp + 7;
        const char *s1 = strchr(after_repos, '/');
        if (s1 && s1 > after_repos) {
            const char *s2 = strchr(s1 + 1, '/');
            if (s2 && s2 > s1 + 1) {
                endpoint = s2; /* starts with '/' */
            }
        }
    }

    const char *method = method_opt ? method_opt : ((nfields > 0 || has_input) ? "POST" : "GET");
    if (strcasecmp(method, "GET") == 0 || strcasecmp(method, "HEAD") == 0) {
        free(lower_ep);
        free(fields);
        return true;
    }

    bool blocked = false;
    /* 1. /\/contents(?:\/|$)/ without explicitFeature('branch') */
    if ((strstr(endpoint, "/contents/") != NULL || has_suffix(endpoint, "/contents")) &&
        !explicit_feature_field(fields, nfields, has_input, "branch")) {
        blocked = true;
    }
    /* 2. /\/merges$/ without explicitFeature('base') */
    if (!blocked && has_suffix(endpoint, "/merges") &&
        !explicit_feature_field(fields, nfields, has_input, "base")) {
        blocked = true;
    }
    /* 3. /\/git\/refs?$/ without explicitFeature('ref') */
    if (!blocked && (has_suffix(endpoint, "/git/ref") || has_suffix(endpoint, "/git/refs")) &&
        !explicit_feature_field(fields, nfields, has_input, "ref")) {
        blocked = true;
    }
    /* 4. /\/git\/refs?\/heads\/(main|master|\{branch\}|:branch)(?:\/|$)/ */
    if (!blocked) {
        const char *scan = endpoint;
        while ((scan = strstr(scan, "/git/ref")) != NULL) {
            const char *q = scan + 8;
            if (*q == 's') q++;
            if (has_prefix(q, "/heads/") && match_protected_branch_token(q + 7, NULL)) {
                blocked = true;
                break;
            }
            scan += 1;
        }
    }
    /* 5. /\/branches\/(main|master|\{branch\}|:branch)\/protection(?:\/|$)/ */
    if (!blocked) {
        const char *scan = endpoint;
        while ((scan = strstr(scan, "/branches/")) != NULL) {
            const char *q = scan + 10;
            size_t tlen = 0;
            if (match_protected_branch_token(q, &tlen)) {
                const char *after = q + tlen;
                if (strcmp(after, "/protection") == 0 || has_prefix(after, "/protection/")) {
                    blocked = true;
                    break;
                }
            }
            scan += 1;
        }
    }
    /* 6. /\/pulls\/[^/]+\/merge$/ */
    if (!blocked && has_suffix(endpoint, "/merge")) {
        size_t elen = strlen(endpoint);
        const char *merge_pos = endpoint + elen - 6;
        const char *scan = endpoint;
        while ((scan = strstr(scan, "/pulls/")) != NULL) {
            const char *num = scan + 7;
            if (num < merge_pos && memchr(num, '/', (size_t)(merge_pos - num)) == NULL) {
                blocked = true;
                break;
            }
            scan += 1;
        }
    }

    free(lower_ep);
    free(fields);
    if (blocked) {
        *reason = "gh api write to a protected or unspecified branch or PR merge endpoint";
        return false;
    }
    return true;
}

static bool guard_subcommand(bool is_gh, int *idx, int argc, char **argv,
                             const char **verb_out, const char **reason) {
    *verb_out = NULL;
    while (*idx < argc && argv[*idx][0] == '-') {
        const char *flag = argv[(*idx)++];
        if (strcmp(flag, "--help") == 0 || strcmp(flag, "-h") == 0 ||
            strcmp(flag, "--version") == 0) {
            continue;
        }
        if (is_gh) {
            if (strcmp(flag, "-R") == 0 || strcmp(flag, "--repo") == 0 ||
                strcmp(flag, "--hostname") == 0) {
                if (*idx < argc) (*idx)++;
            } else if ((flag[1] == 'R' && flag[2] != '\0') ||
                       has_prefix(flag, "--repo=") ||
                       has_prefix(flag, "--hostname=")) {
                continue;
            } else {
                *reason = "unrecognized gh global option";
                return false;
            }
        } else {
            if (strcmp(flag, "-C") == 0 || strcmp(flag, "-c") == 0 ||
                strcmp(flag, "--git-dir") == 0 || strcmp(flag, "--work-tree") == 0) {
                if (*idx < argc) (*idx)++;
            } else if (((flag[1] == 'C' || flag[1] == 'c') && flag[2] != '\0') ||
                       has_prefix(flag, "--git-dir=") ||
                       has_prefix(flag, "--work-tree=") ||
                       strcmp(flag, "--no-pager") == 0) {
                continue;
            } else {
                *reason = "unrecognized git global option";
                return false;
            }
        }
    }
    if (*idx < argc) {
        *verb_out = argv[(*idx)++];
    }
    return true;
}

static bool check_exec_guard(int argc, char **argv, const char **reason_out) {
    static char dynamic_reason[128];
    *reason_out = "";
    const char *cmd = (argc > 0 && argv[0]) ? argv[0] : "";
    const char *base = path_basename_const(cmd);
    char *tool = str_lower_dup(base);
    if (!tool) {
        *reason_out = "out of memory";
        return false;
    }
    if (has_suffix(tool, ".exe")) {
        tool[strlen(tool) - 4] = '\0';
    }
    bool is_gh = (strcmp(tool, "gh") == 0);
    bool is_git = (strcmp(tool, "git") == 0);
    free(tool);

    if (!is_gh && !is_git) {
        *reason_out = "exec requires a direct gh or git command";
        return false;
    }

    int idx = 1;
    const char *verb = NULL;
    if (!guard_subcommand(is_gh, &idx, argc, argv, &verb, reason_out)) {
        return false;
    }
    if (!verb) return true;

    if (is_git) {
        if (strcmp(verb, "push") == 0) {
            return guard_check_push(argc - idx, argv + idx, reason_out);
        }
        return true;
    }

    if (strcmp(verb, "api") == 0) {
        return guard_check_api(argc - idx, argv + idx, reason_out);
    }

    if (strcmp(verb, "pr") == 0 || strcmp(verb, "repo") == 0 || strcmp(verb, "release") == 0) {
        const char *action = NULL;
        if (!guard_subcommand(true, &idx, argc, argv, &action, reason_out)) {
            return false;
        }
        if (action &&
            ((strcmp(verb, "pr") == 0 && strcmp(action, "merge") == 0) ||
             (strcmp(verb, "repo") == 0 && strcmp(action, "delete") == 0) ||
             (strcmp(verb, "release") == 0 &&
              (strcmp(action, "create") == 0 || strcmp(action, "delete") == 0)))) {
            snprintf(dynamic_reason, sizeof(dynamic_reason),
                     "gh %s %s is prohibited with an app token", verb, action);
            *reason_out = dynamic_reason;
            return false;
        }
    }
    return true;
}

/* =========================================================================
 * Minimal strict JSON parser for policy.json & gh-app-token.json
 * ========================================================================= */

typedef struct {
    const char *src;
    size_t len;
    size_t pos;
    int depth;
} JsonCursor;

static void json_skip_ws(JsonCursor *jc) {
    while (jc->pos < jc->len) {
        unsigned char c = (unsigned char)jc->src[jc->pos];
        if (c == ' ' || c == '\t' || c == '\r' || c == '\n') jc->pos++;
        else break;
    }
}

static bool json_append_utf8(StrBuf *out, uint32_t cp) {
    if (cp <= 0x7F) {
        return sb_append_char(out, (char)cp);
    } else if (cp <= 0x7FF) {
        char b[2] = {(char)(0xC0 | (cp >> 6)), (char)(0x80 | (cp & 0x3F))};
        return sb_append_mem(out, b, 2);
    } else if (cp <= 0xFFFF) {
        char b[3] = {
            (char)(0xE0 | (cp >> 12)),
            (char)(0x80 | ((cp >> 6) & 0x3F)),
            (char)(0x80 | (cp & 0x3F))
        };
        return sb_append_mem(out, b, 3);
    } else if (cp <= 0x10FFFF) {
        char b[4] = {
            (char)(0xF0 | (cp >> 18)),
            (char)(0x80 | ((cp >> 12) & 0x3F)),
            (char)(0x80 | ((cp >> 6) & 0x3F)),
            (char)(0x80 | (cp & 0x3F))
        };
        return sb_append_mem(out, b, 4);
    }
    return false;
}

static bool json_parse_hex4(JsonCursor *jc, uint32_t *out) {
    if (jc->pos + 4 > jc->len) return false;
    uint32_t v = 0;
    for (int i = 0; i < 4; i++) {
        int h = hex_val(jc->src[jc->pos++]);
        if (h < 0) return false;
        v = (v << 4) | (uint32_t)h;
    }
    *out = v;
    return true;
}

static bool json_parse_string(JsonCursor *jc, StrBuf *out) {
    json_skip_ws(jc);
    if (jc->pos >= jc->len || jc->src[jc->pos] != '"') return false;
    jc->pos++;
    if (out) sb_init(out);

    while (jc->pos < jc->len) {
        unsigned char c = (unsigned char)jc->src[jc->pos++];
        if (c == '"') {
            if (out && !out->data) {
                if (!sb_append_mem(out, "", 0)) return false;
            }
            return true;
        }
        if (c < 0x20) {
            if (out) sb_free(out);
            return false;
        }
        if (c == '\\') {
            if (jc->pos >= jc->len) {
                if (out) sb_free(out);
                return false;
            }
            char esc = jc->src[jc->pos++];
            char decoded = 0;
            switch (esc) {
                case '"': decoded = '"'; break;
                case '\\': decoded = '\\'; break;
                case '/': decoded = '/'; break;
                case 'b': decoded = '\b'; break;
                case 'f': decoded = '\f'; break;
                case 'n': decoded = '\n'; break;
                case 'r': decoded = '\r'; break;
                case 't': decoded = '\t'; break;
                case 'u': {
                    uint32_t cp = 0;
                    if (!json_parse_hex4(jc, &cp)) {
                        if (out) sb_free(out);
                        return false;
                    }
                    if (cp >= 0xD800 && cp <= 0xDBFF) {
                        if (jc->pos + 2 <= jc->len && jc->src[jc->pos] == '\\' &&
                            jc->src[jc->pos + 1] == 'u') {
                            jc->pos += 2;
                            uint32_t low = 0;
                            if (!json_parse_hex4(jc, &low) || low < 0xDC00 || low > 0xDFFF) {
                                if (out) sb_free(out);
                                return false;
                            }
                            cp = 0x10000 + (((cp - 0xD800) << 10) | (low - 0xDC00));
                        } else {
                            if (out) sb_free(out);
                            return false;
                        }
                    } else if (cp >= 0xDC00 && cp <= 0xDFFF) {
                        if (out) sb_free(out);
                        return false;
                    }
                    if (out && !json_append_utf8(out, cp)) {
                        sb_free(out);
                        return false;
                    }
                    continue;
                }
                default:
                    if (out) sb_free(out);
                    return false;
            }
            if (out && !sb_append_char(out, decoded)) {
                sb_free(out);
                return false;
            }
        } else {
            if (out && !sb_append_char(out, (char)c)) {
                sb_free(out);
                return false;
            }
        }
    }
    if (out) sb_free(out);
    return false;
}

static bool json_parse_number_raw(JsonCursor *jc, StrBuf *raw_out, double *num_out) {
    json_skip_ws(jc);
    size_t start = jc->pos;
    if (jc->pos < jc->len && jc->src[jc->pos] == '-') jc->pos++;
    if (jc->pos >= jc->len) return false;
    if (jc->src[jc->pos] == '0') {
        jc->pos++;
    } else if (isdigit((unsigned char)jc->src[jc->pos])) {
        while (jc->pos < jc->len && isdigit((unsigned char)jc->src[jc->pos])) jc->pos++;
    } else {
        return false;
    }
    if (jc->pos < jc->len && jc->src[jc->pos] == '.') {
        jc->pos++;
        if (jc->pos >= jc->len || !isdigit((unsigned char)jc->src[jc->pos])) return false;
        while (jc->pos < jc->len && isdigit((unsigned char)jc->src[jc->pos])) jc->pos++;
    }
    if (jc->pos < jc->len && (jc->src[jc->pos] == 'e' || jc->src[jc->pos] == 'E')) {
        jc->pos++;
        if (jc->pos < jc->len && (jc->src[jc->pos] == '+' || jc->src[jc->pos] == '-')) jc->pos++;
        if (jc->pos >= jc->len || !isdigit((unsigned char)jc->src[jc->pos])) return false;
        while (jc->pos < jc->len && isdigit((unsigned char)jc->src[jc->pos])) jc->pos++;
    }
    size_t nlen = jc->pos - start;
    if (nlen == 0 || nlen > 128) return false;
    char tmp[130];
    memcpy(tmp, jc->src + start, nlen);
    tmp[nlen] = '\0';
    errno = 0;
    char *endp = NULL;
    double d = strtod(tmp, &endp);
    if (endp != tmp + nlen || errno == ERANGE || d != d) return false;
    if (num_out) *num_out = d;
    if (raw_out) {
        sb_init(raw_out);
        if (!sb_append_mem(raw_out, tmp, nlen)) return false;
    }
    return true;
}

static bool json_skip_value(JsonCursor *jc) {
    json_skip_ws(jc);
    if (jc->pos >= jc->len || jc->depth > 64) return false;
    char c = jc->src[jc->pos];
    if (c == '"') {
        return json_parse_string(jc, NULL);
    }
    if (c == '-' || isdigit((unsigned char)c)) {
        return json_parse_number_raw(jc, NULL, NULL);
    }
    if (c == 't') {
        if (jc->pos + 4 <= jc->len && memcmp(jc->src + jc->pos, "true", 4) == 0) {
            jc->pos += 4;
            return true;
        }
        return false;
    }
    if (c == 'f') {
        if (jc->pos + 5 <= jc->len && memcmp(jc->src + jc->pos, "false", 5) == 0) {
            jc->pos += 5;
            return true;
        }
        return false;
    }
    if (c == 'n') {
        if (jc->pos + 4 <= jc->len && memcmp(jc->src + jc->pos, "null", 4) == 0) {
            jc->pos += 4;
            return true;
        }
        return false;
    }
    if (c == '[') {
        jc->pos++;
        jc->depth++;
        json_skip_ws(jc);
        if (jc->pos < jc->len && jc->src[jc->pos] == ']') {
            jc->pos++;
            jc->depth--;
            return true;
        }
        for (;;) {
            if (!json_skip_value(jc)) return false;
            json_skip_ws(jc);
            if (jc->pos >= jc->len) return false;
            if (jc->src[jc->pos] == ',') {
                jc->pos++;
                continue;
            }
            if (jc->src[jc->pos] == ']') {
                jc->pos++;
                jc->depth--;
                return true;
            }
            return false;
        }
    }
    if (c == '{') {
        jc->pos++;
        jc->depth++;
        json_skip_ws(jc);
        if (jc->pos < jc->len && jc->src[jc->pos] == '}') {
            jc->pos++;
            jc->depth--;
            return true;
        }
        for (;;) {
            if (!json_parse_string(jc, NULL)) return false;
            json_skip_ws(jc);
            if (jc->pos >= jc->len || jc->src[jc->pos] != ':') return false;
            jc->pos++;
            if (!json_skip_value(jc)) return false;
            json_skip_ws(jc);
            if (jc->pos >= jc->len) return false;
            if (jc->src[jc->pos] == ',') {
                jc->pos++;
                continue;
            }
            if (jc->src[jc->pos] == '}') {
                jc->pos++;
                jc->depth--;
                return true;
            }
            return false;
        }
    }
    return false;
}

/* Parse a JSON string or non-zero number into string form (for clientId / appId / installationId). */
static bool json_parse_id_field(JsonCursor *jc, StrBuf *out, bool *present_out) {
    json_skip_ws(jc);
    if (jc->pos >= jc->len) return false;
    char c = jc->src[jc->pos];
    if (c == '"') {
        StrBuf s;
        if (!json_parse_string(jc, &s)) return false;
        sb_free(out);
        *out = s;
        *present_out = (out->len > 0);
        return true;
    }
    if (c == '-' || isdigit((unsigned char)c)) {
        StrBuf raw;
        double d = 0.0;
        if (!json_parse_number_raw(jc, &raw, &d)) return false;
        sb_free(out);
        if (d == 0.0) {
            sb_free(&raw);
            sb_init(out);
            *present_out = false;
        } else {
            *out = raw;
            *present_out = true;
        }
        return true;
    }
    if (c == 'n' && jc->pos + 4 <= jc->len && memcmp(jc->src + jc->pos, "null", 4) == 0) {
        jc->pos += 4;
        sb_free(out);
        *present_out = false;
        return true;
    }
    return json_skip_value(jc);
}

typedef struct {
    StrBuf house;
    StrBuf state_dir;
    bool has_github_app;
    StrBuf client_id;
    bool has_client_id;
    StrBuf app_id;
    bool has_app_id;
    StrBuf installation_id;
    bool has_installation_id;
    StrBuf private_key_path;
    StrBuf api_url;
    StrBuf token_cache_path;
} PolicyData;

static void policy_data_init(PolicyData *pd) {
    memset(pd, 0, sizeof(*pd));
}

static void policy_data_free(PolicyData *pd) {
    sb_free(&pd->house);
    sb_free(&pd->state_dir);
    sb_free(&pd->client_id);
    sb_free(&pd->app_id);
    sb_free(&pd->installation_id);
    sb_free(&pd->private_key_path);
    sb_free(&pd->api_url);
    sb_free(&pd->token_cache_path);
}

static bool parse_github_app_obj(JsonCursor *jc, PolicyData *pd) {
    json_skip_ws(jc);
    if (jc->pos >= jc->len || jc->src[jc->pos] != '{') return false;
    jc->pos++;
    pd->has_github_app = true;
    json_skip_ws(jc);
    if (jc->pos < jc->len && jc->src[jc->pos] == '}') {
        jc->pos++;
        return true;
    }
    for (;;) {
        StrBuf key;
        if (!json_parse_string(jc, &key)) return false;
        json_skip_ws(jc);
        if (jc->pos >= jc->len || jc->src[jc->pos] != ':') {
            sb_free(&key);
            return false;
        }
        jc->pos++;
        json_skip_ws(jc);

        bool ok = true;
        if (strcmp(key.data, "clientId") == 0) {
            ok = json_parse_id_field(jc, &pd->client_id, &pd->has_client_id);
        } else if (strcmp(key.data, "appId") == 0) {
            ok = json_parse_id_field(jc, &pd->app_id, &pd->has_app_id);
        } else if (strcmp(key.data, "installationId") == 0) {
            ok = json_parse_id_field(jc, &pd->installation_id, &pd->has_installation_id);
        } else if (strcmp(key.data, "privateKeyPath") == 0 && jc->pos < jc->len &&
                   jc->src[jc->pos] == '"') {
            sb_free(&pd->private_key_path);
            ok = json_parse_string(jc, &pd->private_key_path);
        } else if (strcmp(key.data, "apiUrl") == 0 && jc->pos < jc->len &&
                   jc->src[jc->pos] == '"') {
            sb_free(&pd->api_url);
            ok = json_parse_string(jc, &pd->api_url);
        } else if (strcmp(key.data, "tokenCachePath") == 0 && jc->pos < jc->len &&
                   jc->src[jc->pos] == '"') {
            sb_free(&pd->token_cache_path);
            ok = json_parse_string(jc, &pd->token_cache_path);
        } else {
            ok = json_skip_value(jc);
        }
        sb_free(&key);
        if (!ok) return false;

        json_skip_ws(jc);
        if (jc->pos >= jc->len) return false;
        if (jc->src[jc->pos] == ',') {
            jc->pos++;
            continue;
        }
        if (jc->src[jc->pos] == '}') {
            jc->pos++;
            return true;
        }
        return false;
    }
}

static bool parse_policy_json(const char *src, size_t len, PolicyData *pd) {
    policy_data_init(pd);
    JsonCursor jc = {src, len, 0, 0};
    json_skip_ws(&jc);
    if (jc.pos >= jc.len || jc.src[jc.pos] != '{') return false;
    jc.pos++;
    json_skip_ws(&jc);
    if (jc.pos < jc.len && jc.src[jc.pos] == '}') {
        jc.pos++;
        json_skip_ws(&jc);
        return jc.pos == jc.len;
    }
    for (;;) {
        StrBuf key;
        if (!json_parse_string(&jc, &key)) return false;
        json_skip_ws(&jc);
        if (jc.pos >= jc.len || jc.src[jc.pos] != ':') {
            sb_free(&key);
            return false;
        }
        jc.pos++;
        json_skip_ws(&jc);

        bool ok = true;
        if (strcmp(key.data, "house") == 0 && jc.pos < jc.len && jc.src[jc.pos] == '"') {
            sb_free(&pd->house);
            ok = json_parse_string(&jc, &pd->house);
        } else if (strcmp(key.data, "stateDir") == 0 && jc.pos < jc.len && jc.src[jc.pos] == '"') {
            sb_free(&pd->state_dir);
            ok = json_parse_string(&jc, &pd->state_dir);
        } else if (strcmp(key.data, "githubApp") == 0 && jc.pos < jc.len && jc.src[jc.pos] == '{') {
            ok = parse_github_app_obj(&jc, pd);
        } else {
            ok = json_skip_value(&jc);
        }
        sb_free(&key);
        if (!ok) return false;

        json_skip_ws(&jc);
        if (jc.pos >= jc.len) return false;
        if (jc.src[jc.pos] == ',') {
            jc.pos++;
            continue;
        }
        if (jc.src[jc.pos] == '}') {
            jc.pos++;
            json_skip_ws(&jc);
            return jc.pos == jc.len;
        }
        return false;
    }
}

typedef struct {
    StrBuf identity;
    StrBuf token;
    double expires_at_ms;
    bool has_identity;
    bool has_token;
    bool has_expires;
} TokenCacheData;

static void token_cache_free(TokenCacheData *tc) {
    sb_free(&tc->identity);
    sb_secure_free(&tc->token);
    tc->expires_at_ms = 0.0;
    tc->has_identity = false;
    tc->has_token = false;
    tc->has_expires = false;
}

static bool parse_token_cache_json(const char *src, size_t len, TokenCacheData *tc) {
    memset(tc, 0, sizeof(*tc));
    JsonCursor jc = {src, len, 0, 0};
    json_skip_ws(&jc);
    if (jc.pos >= jc.len || jc.src[jc.pos] != '{') return false;
    jc.pos++;
    json_skip_ws(&jc);
    if (jc.pos < jc.len && jc.src[jc.pos] == '}') {
        jc.pos++;
        json_skip_ws(&jc);
        return jc.pos == jc.len;
    }
    for (;;) {
        StrBuf key;
        if (!json_parse_string(&jc, &key)) return false;
        json_skip_ws(&jc);
        if (jc.pos >= jc.len || jc.src[jc.pos] != ':') {
            sb_free(&key);
            return false;
        }
        jc.pos++;
        json_skip_ws(&jc);

        bool ok = true;
        if (strcmp(key.data, "identity") == 0 && jc.pos < jc.len && jc.src[jc.pos] == '"') {
            sb_free(&tc->identity);
            ok = json_parse_string(&jc, &tc->identity);
            if (ok) tc->has_identity = true;
        } else if (strcmp(key.data, "token") == 0 && jc.pos < jc.len && jc.src[jc.pos] == '"') {
            sb_secure_free(&tc->token);
            ok = json_parse_string(&jc, &tc->token);
            if (ok) tc->has_token = (tc->token.len > 0);
        } else if (strcmp(key.data, "expiresAtMs") == 0 && jc.pos < jc.len &&
                   (jc.src[jc.pos] == '-' || isdigit((unsigned char)jc.src[jc.pos]))) {
            ok = json_parse_number_raw(&jc, NULL, &tc->expires_at_ms);
            if (ok) tc->has_expires = true;
        } else {
            ok = json_skip_value(&jc);
        }
        sb_free(&key);
        if (!ok) return false;

        json_skip_ws(&jc);
        if (jc.pos >= jc.len) return false;
        if (jc.src[jc.pos] == ',') {
            jc.pos++;
            continue;
        }
        if (jc.src[jc.pos] == '}') {
            jc.pos++;
            json_skip_ws(&jc);
            return jc.pos == jc.len;
        }
        return false;
    }
}

/* =========================================================================
 * siso-gh-app fast-path: policy + cached token resolution (ZERO Node startup!)
 * ========================================================================= */

typedef struct {
    const char *house;
    const char *config;
    const char *state_dir;
} AppFlags;

static bool is_valid_house_name(const char *s) {
    if (!s || !isalnum((unsigned char)s[0])) return false;
    for (const char *p = s + 1; *p; p++) {
        unsigned char c = (unsigned char)*p;
        if (!(isalnum(c) || c == '_' || c == '-')) return false;
    }
    return true;
}

static bool try_parse_siso_gh_app_route(const RouteCmd *rc, AppFlags *flags_out) {
    memset(flags_out, 0, sizeof(*flags_out));
    if (rc->argc < 2) return false;

    size_t idx = 0;
    const char *b0 = path_basename_const(rc->argv[0]);
    if (strcmp(b0, "node") == 0) {
        if (rc->argc < 3) return false;
        idx = 1;
    }

    const char *b_app = path_basename_const(rc->argv[idx]);
    if (strcmp(b_app, "siso-gh-app") != 0 && strcmp(b_app, "siso-gh-app.mjs") != 0) {
        return false;
    }
    idx++;

    if (strcmp(rc->argv[rc->argc - 1], "exec") != 0) return false;
    size_t end = rc->argc - 1;

    while (idx < end) {
        const char *arg = rc->argv[idx++];
        if (strcmp(arg, "--house") == 0) {
            if (idx >= end || has_prefix(rc->argv[idx], "--")) return false;
            flags_out->house = rc->argv[idx++];
        } else if (strcmp(arg, "--config") == 0) {
            if (idx >= end || has_prefix(rc->argv[idx], "--")) return false;
            flags_out->config = rc->argv[idx++];
        } else if (strcmp(arg, "--state-dir") == 0) {
            if (idx >= end || has_prefix(rc->argv[idx], "--")) return false;
            flags_out->state_dir = rc->argv[idx++];
        } else {
            return false;
        }
    }
    return true;
}

static bool normalize_api_base(const char *raw, StrBuf *out) {
    sb_init(out);
    const char *url = (raw && raw[0] != '\0') ? raw : "https://api.github.com";

    const char *sep = strstr(url, "://");
    if (!sep) return false;
    size_t slen = (size_t)(sep - url);
    bool is_https = (slen == 5 && strncasecmp(url, "https", 5) == 0);
    bool is_http = (slen == 4 && strncasecmp(url, "http", 4) == 0);
    if (!is_https && !is_http) return false;

    const char *auth = sep + 3;
    if (*auth == '\0') return false;
    /* Reject userinfo, query, fragment, whitespace for safety; Node handles exotic URLs. */
    if (strpbrk(auth, "@?# \t\r\n") != NULL) return false;

    const char *slash = strchr(auth, '/');
    size_t auth_len = slash ? (size_t)(slash - auth) : strlen(auth);
    if (auth_len == 0) return false;

    const char *colon = (const char *)memchr(auth, ':', auth_len);
    size_t host_len = colon ? (size_t)(colon - auth) : auth_len;
    if (host_len == 0) return false;

    char *host = str_lower_dup_len(auth, host_len);
    if (!host) return false;

    if (is_http && strcmp(host, "127.0.0.1") != 0 && strcmp(host, "localhost") != 0) {
        free(host);
        return false;
    }

    const char *port = NULL;
    size_t port_len = 0;
    if (colon) {
        port = colon + 1;
        port_len = auth_len - host_len - 1;
        if (port_len == 0 || port_len > 5) {
            free(host);
            return false;
        }
        unsigned long pnum = 0;
        for (size_t i = 0; i < port_len; i++) {
            if (!isdigit((unsigned char)port[i])) {
                free(host);
                return false;
            }
            pnum = pnum * 10 + (unsigned long)(port[i] - '0');
        }
        if (pnum > 65535) {
            free(host);
            return false;
        }
        if ((is_https && pnum == 443) || (is_http && pnum == 80)) {
            port = NULL;
            port_len = 0;
        }
    }

    bool ok = sb_append_str(out, is_https ? "https://" : "http://") &&
              sb_append_str(out, host);
    free(host);
    if (!ok) {
        sb_free(out);
        return false;
    }
    if (port && port_len > 0) {
        if (!sb_append_char(out, ':') || !sb_append_mem(out, port, port_len)) {
            sb_free(out);
            return false;
        }
    }
    if (slash) {
        if (!sb_append_str(out, slash)) {
            sb_free(out);
            return false;
        }
    }
    /* Match JS `.replace(/\/$/, '')`: strip at most one trailing '/'. */
    if (out->len > 0 && out->data[out->len - 1] == '/') {
        out->data[--out->len] = '\0';
    }
    return true;
}

static bool resolve_cached_app_token(const AppFlags *flags, StrBuf *token_out) {
    sb_init(token_out);

    const char *house = flags->house ? flags->house : env_nonempty("SISO_HOUSE");
    if (house && !is_valid_house_name(house)) return false;

    StrBuf policy_path;
    sb_init(&policy_path);
    if (flags->config) {
        if (!expand_home_path(flags->config, &policy_path)) {
            sb_free(&policy_path);
            return false;
        }
    } else if (house) {
        const char *xdg = env_nonempty("XDG_CONFIG_HOME");
        StrBuf pdir;
        if (xdg) {
            if (!path_join2(&pdir, xdg, "siso-stack/policy.d")) {
                sb_free(&pdir);
                return false;
            }
        } else {
            const char *home = getenv("HOME");
            if (!path_join2(&pdir, home ? home : "", ".config/siso-stack/policy.d")) {
                sb_free(&pdir);
                return false;
            }
        }
        StrBuf fname;
        sb_init(&fname);
        bool ok = sb_append_str(&fname, house) && sb_append_str(&fname, ".json") &&
                  path_join2(&policy_path, pdir.data, fname.data);
        sb_free(&pdir);
        sb_free(&fname);
        if (!ok) {
            sb_free(&policy_path);
            return false;
        }
    } else {
        return false;
    }

    StrBuf policy_raw;
    sb_init(&policy_raw);
    if (!read_file_limited(policy_path.data, &policy_raw, 256 * 1024)) {
        sb_free(&policy_path);
        sb_free(&policy_raw);
        return false;
    }
    sb_free(&policy_path);

    PolicyData pd;
    if (!parse_policy_json(policy_raw.data, policy_raw.len, &pd)) {
        sb_free(&policy_raw);
        policy_data_free(&pd);
        return false;
    }
    sb_free(&policy_raw);

    if (!pd.has_github_app || !pd.has_installation_id || pd.private_key_path.len == 0) {
        policy_data_free(&pd);
        return false;
    }
    const char *issuer = pd.has_client_id ? pd.client_id.data
                       : (pd.has_app_id ? pd.app_id.data : NULL);
    if (!issuer || issuer[0] == '\0') {
        policy_data_free(&pd);
        return false;
    }

    StrBuf api;
    if (!normalize_api_base(pd.api_url.data, &api)) {
        policy_data_free(&pd);
        return false;
    }

    const char *name = house ? house : (pd.house.len > 0 ? pd.house.data : "default");
    if (!is_valid_house_name(name)) {
        sb_free(&api);
        policy_data_free(&pd);
        return false;
    }

    StrBuf state_dir;
    sb_init(&state_dir);
    const char *raw_state = flags->state_dir ? flags->state_dir
                          : env_nonempty("SISO_FLEET_STATE_DIR");
    if (!raw_state && pd.state_dir.len > 0) raw_state = pd.state_dir.data;

    bool state_ok = false;
    if (raw_state) {
        state_ok = expand_home_path(raw_state, &state_dir);
    } else {
        const char *home = getenv("HOME");
        StrBuf base;
        if (path_join2(&base, home ? home : "", ".local/state/siso-stack")) {
            state_ok = path_join2(&state_dir, base.data, name);
        }
        sb_free(&base);
    }
    if (!state_ok) {
        sb_free(&state_dir);
        sb_free(&api);
        policy_data_free(&pd);
        return false;
    }

    StrBuf cache_path;
    sb_init(&cache_path);
    bool cache_ok = false;
    if (pd.token_cache_path.len > 0) {
        cache_ok = expand_home_path(pd.token_cache_path.data, &cache_path);
    } else {
        cache_ok = path_join2(&cache_path, state_dir.data, "gh-app-token.json");
    }
    sb_free(&state_dir);
    if (!cache_ok) {
        sb_free(&cache_path);
        sb_free(&api);
        policy_data_free(&pd);
        return false;
    }

    StrBuf identity;
    sb_init(&identity);
    bool id_ok = sb_append_str(&identity, api.data) &&
                 sb_append_char(&identity, '|') &&
                 sb_append_str(&identity, issuer) &&
                 sb_append_char(&identity, '|') &&
                 sb_append_str(&identity, pd.installation_id.data);
    sb_free(&api);
    policy_data_free(&pd);
    if (!id_ok) {
        sb_free(&identity);
        sb_free(&cache_path);
        return false;
    }

    /* Read cached token file (must be regular file, <= 64 KiB). */
    struct stat cst;
    if (stat(cache_path.data, &cst) != 0 || !S_ISREG(cst.st_mode)) {
        sb_free(&identity);
        sb_free(&cache_path);
        return false;
    }
    StrBuf cache_raw;
    sb_init(&cache_raw);
    if (!read_file_limited(cache_path.data, &cache_raw, 65536)) {
        sb_free(&identity);
        sb_free(&cache_path);
        sb_secure_free(&cache_raw);
        return false;
    }
    sb_free(&cache_path);

    TokenCacheData tc;
    bool parsed = parse_token_cache_json(cache_raw.data, cache_raw.len, &tc);
    sb_secure_free(&cache_raw);
    if (!parsed || !tc.has_identity || !tc.has_token || !tc.has_expires) {
        token_cache_free(&tc);
        sb_free(&identity);
        return false;
    }

    /* Reject control characters / newlines inside token before exporting to env. */
    bool token_clean = (tc.token.len > 0);
    for (size_t i = 0; i < tc.token.len && token_clean; i++) {
        unsigned char c = (unsigned char)tc.token.data[i];
        if (c < 0x20 || c == 0x7f) token_clean = false;
    }

    struct timespec ts;
    if (clock_gettime(CLOCK_REALTIME, &ts) != 0) {
        token_cache_free(&tc);
        sb_free(&identity);
        return false;
    }
    double now_ms = (double)ts.tv_sec * 1000.0 + (double)(ts.tv_nsec / 1000000L);

    bool fresh = token_clean &&
                 strcmp(tc.identity.data, identity.data) == 0 &&
                 now_ms < (tc.expires_at_ms - TOKEN_MARGIN_MS);
    sb_free(&identity);

    if (!fresh) {
        token_cache_free(&tc);
        return false;
    }

    *token_out = tc.token;
    tc.token.data = NULL;
    tc.token.len = 0;
    tc.token.cap = 0;
    token_cache_free(&tc);
    return true;
}

/* =========================================================================
 * Route counter append (single open + 1-byte write, zero forks)
 * ========================================================================= */

static void count_route(char letter) {
    StrBuf dir;
    const char *xdg = env_nonempty("XDG_STATE_HOME");
    if (xdg) {
        if (!path_join2(&dir, xdg, "siso-gh-route")) return;
    } else {
        const char *home = getenv("HOME");
        if (!path_join2(&dir, home ? home : "", ".local/state/siso-gh-route")) return;
    }

    time_t now = time(NULL);
    struct tm gmt;
    if (!gmtime_r(&now, &gmt)) {
        sb_free(&dir);
        return;
    }
    char stamp[16];
    if (strftime(stamp, sizeof(stamp), "%Y%m%d%H", &gmt) == 0) {
        sb_free(&dir);
        return;
    }

    StrBuf file;
    if (!path_join2(&file, dir.data, stamp)) {
        sb_free(&dir);
        return;
    }

    int fd = open(file.data, O_WRONLY | O_CREAT | O_APPEND, 0600);
    if (fd < 0 && errno == ENOENT) {
        if (mkdir_p(dir.data, 0700)) {
            fd = open(file.data, O_WRONLY | O_CREAT | O_APPEND, 0600);
        }
    }
    if (fd >= 0) {
        (void)write_all(fd, &letter, 1);
        close(fd);
    }

    sb_free(&file);
    sb_free(&dir);
}

/* =========================================================================
 * Signal-safe child execution with dual-pipe poll() capture & login fallback
 * ========================================================================= */

static volatile sig_atomic_t g_child_pid = 0;
static volatile sig_atomic_t g_got_signal = 0;

static void handle_stop_signal(int sig) {
    g_got_signal = sig;
    pid_t pid = (pid_t)g_child_pid;
    if (pid > 0) {
        kill(pid, SIGTERM);
    }
}

static bool should_fallback_to_login(int status, const StrBuf *out, const StrBuf *err) {
    if (status == 0) return false;
    if (out->len == 0 && !mem_contains_exact(err->data ? err->data : "", err->len, "HTTP 304")) {
        return true;
    }
    const char *e = err->data ? err->data : "";
    static const char *const triggers[] = {
        "HTTP 401",
        "HTTP 403",
        "HTTP 404",
        "HTTP 429",
        "not accessible",
        "Could not resolve to a ",
        "Could not resolve to an ",
        "rate limit"
    };
    for (size_t i = 0; i < sizeof(triggers) / sizeof(triggers[0]); i++) {
        if (mem_contains_ci(e, err->len, triggers[i])) return true;
    }
    return false;
}

static char **build_child_env(const char *gh_token, char **token_entry_out) {
    *token_entry_out = NULL;
    size_t count = 0;
    if (environ) {
        while (environ[count]) count++;
    }
    char **envp = (char **)malloc((count + 3) * sizeof(char *));
    if (!envp) return NULL;

    size_t j = 0;
    for (size_t i = 0; i < count; i++) {
        if (has_prefix(environ[i], "SISO_GH_ROUTE=")) continue;
        if (gh_token && has_prefix(environ[i], "GH_TOKEN=")) continue;
        envp[j++] = environ[i];
    }
    envp[j++] = (char *)"SISO_GH_ROUTE=off";
    if (gh_token) {
        size_t tlen = strlen(gh_token);
        char *entry = (char *)malloc(9 + tlen + 1);
        if (!entry) {
            free(envp);
            return NULL;
        }
        memcpy(entry, "GH_TOKEN=", 9);
        memcpy(entry + 9, gh_token, tlen + 1);
        envp[j++] = entry;
        *token_entry_out = entry;
    }
    envp[j] = NULL;
    return envp;
}

static int run_captured_child(char *const child_argv[], const char *gh_token,
                              StrBuf *out_buf, StrBuf *err_buf) {
    sb_init(out_buf);
    sb_init(err_buf);

    int out_pipe[2] = {-1, -1};
    int err_pipe[2] = {-1, -1};
    if (pipe(out_pipe) != 0) return 127;
    if (pipe(err_pipe) != 0) {
        close(out_pipe[0]);
        close(out_pipe[1]);
        return 127;
    }

    char *token_entry = NULL;
    char **child_env = build_child_env(gh_token, &token_entry);
    if (!child_env) {
        close(out_pipe[0]);
        close(out_pipe[1]);
        close(err_pipe[0]);
        close(err_pipe[1]);
        return 127;
    }

    /* Block stop signals around spawn so child_pid is registered before handler can fire. */
    sigset_t stop_set, old_mask;
    sigemptyset(&stop_set);
    sigaddset(&stop_set, SIGHUP);
    sigaddset(&stop_set, SIGINT);
    sigaddset(&stop_set, SIGTERM);
    sigprocmask(SIG_BLOCK, &stop_set, &old_mask);

    struct sigaction old_hup, old_int, old_term, old_pipe;
    struct sigaction ign_sa;
    memset(&ign_sa, 0, sizeof(ign_sa));
    ign_sa.sa_handler = SIG_IGN;
    sigaction(SIGPIPE, &ign_sa, &old_pipe);

    posix_spawn_file_actions_t fa;
    posix_spawn_file_actions_init(&fa);
    posix_spawn_file_actions_addopen(&fa, STDIN_FILENO, "/dev/null", O_RDONLY, 0);
    posix_spawn_file_actions_adddup2(&fa, out_pipe[1], STDOUT_FILENO);
    posix_spawn_file_actions_adddup2(&fa, err_pipe[1], STDERR_FILENO);
    posix_spawn_file_actions_addclose(&fa, out_pipe[0]);
    posix_spawn_file_actions_addclose(&fa, out_pipe[1]);
    posix_spawn_file_actions_addclose(&fa, err_pipe[0]);
    posix_spawn_file_actions_addclose(&fa, err_pipe[1]);

    posix_spawnattr_t attr;
    posix_spawnattr_init(&attr);
    sigset_t def_set;
    sigemptyset(&def_set);
    sigaddset(&def_set, SIGHUP);
    sigaddset(&def_set, SIGINT);
    sigaddset(&def_set, SIGTERM);
    sigaddset(&def_set, SIGPIPE);
    posix_spawnattr_setsigdefault(&attr, &def_set);
    posix_spawnattr_setsigmask(&attr, &old_mask);
    posix_spawnattr_setflags(&attr, POSIX_SPAWN_SETSIGDEF | POSIX_SPAWN_SETSIGMASK);

    pid_t pid = -1;
    int spawn_rc = posix_spawnp(&pid, child_argv[0], &fa, &attr, child_argv, child_env);

    posix_spawnattr_destroy(&attr);
    posix_spawn_file_actions_destroy(&fa);

    /* Immediately wipe GH_TOKEN from parent memory after spawn. */
    if (token_entry) {
        secure_zero(token_entry, strlen(token_entry));
        free(token_entry);
    }
    free(child_env);

    close(out_pipe[1]);
    close(err_pipe[1]);

    if (spawn_rc != 0) {
        close(out_pipe[0]);
        close(err_pipe[0]);
        sigaction(SIGPIPE, &old_pipe, NULL);
        sigprocmask(SIG_SETMASK, &old_mask, NULL);
        return (spawn_rc == ENOENT) ? 127 : 126;
    }

    g_got_signal = 0;
    g_child_pid = pid;

    struct sigaction stop_sa;
    memset(&stop_sa, 0, sizeof(stop_sa));
    stop_sa.sa_handler = handle_stop_signal;
    sigemptyset(&stop_sa.sa_mask);
    stop_sa.sa_flags = 0; /* no SA_RESTART so poll()/waitpid() wake immediately */
    sigaction(SIGHUP, &stop_sa, &old_hup);
    sigaction(SIGINT, &stop_sa, &old_int);
    sigaction(SIGTERM, &stop_sa, &old_term);

    sigprocmask(SIG_SETMASK, &old_mask, NULL);

    /* Drain stdout and stderr concurrently with poll() to prevent pipe deadlock. */
    bool out_open = true;
    bool err_open = true;
    char tmp[8192];

    while (out_open || err_open) {
        if (g_got_signal) {
            kill(pid, SIGTERM);
            close(out_pipe[0]);
            close(err_pipe[0]);
            _exit(128 + (int)g_got_signal);
        }

        struct pollfd pfds[2];
        nfds_t nfds = 0;
        int out_idx = -1, err_idx = -1;
        if (out_open) {
            out_idx = (int)nfds;
            pfds[nfds].fd = out_pipe[0];
            pfds[nfds].events = POLLIN;
            pfds[nfds].revents = 0;
            nfds++;
        }
        if (err_open) {
            err_idx = (int)nfds;
            pfds[nfds].fd = err_pipe[0];
            pfds[nfds].events = POLLIN;
            pfds[nfds].revents = 0;
            nfds++;
        }

        int pr = poll(pfds, nfds, -1);
        if (pr < 0) {
            if (errno == EINTR) continue;
            break;
        }

        if (out_idx >= 0 && (pfds[out_idx].revents & (POLLIN | POLLHUP | POLLERR))) {
            ssize_t n = read(out_pipe[0], tmp, sizeof(tmp));
            if (n > 0) {
                if (!sb_append_mem(out_buf, tmp, (size_t)n)) {
                    out_open = false;
                }
            } else if (n == 0 || (n < 0 && errno != EINTR)) {
                out_open = false;
            }
        }
        if (err_idx >= 0 && (pfds[err_idx].revents & (POLLIN | POLLHUP | POLLERR))) {
            ssize_t n = read(err_pipe[0], tmp, sizeof(tmp));
            if (n > 0) {
                if (!sb_append_mem(err_buf, tmp, (size_t)n)) {
                    err_open = false;
                }
            } else if (n == 0 || (n < 0 && errno != EINTR)) {
                err_open = false;
            }
        }
    }

    close(out_pipe[0]);
    close(err_pipe[0]);

    int wstatus = 0;
    for (;;) {
        if (g_got_signal) {
            kill(pid, SIGTERM);
            _exit(128 + (int)g_got_signal);
        }
        pid_t w = waitpid(pid, &wstatus, 0);
        if (w < 0) {
            if (errno == EINTR) continue;
            wstatus = 0;
            break;
        }
        break;
    }

    g_child_pid = 0;
    sigaction(SIGHUP, &old_hup, NULL);
    sigaction(SIGINT, &old_int, NULL);
    sigaction(SIGTERM, &old_term, NULL);
    sigaction(SIGPIPE, &old_pipe, NULL);

    if (WIFEXITED(wstatus)) return WEXITSTATUS(wstatus);
    if (WIFSIGNALED(wstatus)) return 128 + WTERMSIG(wstatus);
    return 1;
}

static int exec_real_gh(StrBuf *real_gh, int argc, char **argv) {
    char **real_argv = (char **)malloc(((size_t)argc + 1) * sizeof(char *));
    if (!real_argv) {
        sb_free(real_gh);
        return 127;
    }
    real_argv[0] = real_gh->data;
    for (int i = 1; i < argc; i++) real_argv[i] = argv[i];
    real_argv[argc] = NULL;
    execvp(real_gh->data, real_argv);
    fprintf(stderr, "siso-gh-route: failed to exec %s: %s\n", real_gh->data, strerror(errno));
    free(real_argv);
    sb_free(real_gh);
    return 127;
}

/* =========================================================================
 * Built-in self-test (--siso-native-selftest)
 * ========================================================================= */

static int run_selftest(int argc, char **argv) {
    /* Sub-mode: --siso-native-selftest --guard <cmd> [args...] */
    if (argc >= 4 && strcmp(argv[2], "--guard") == 0) {
        const char *reason = "";
        if (check_exec_guard(argc - 3, argv + 3, &reason)) {
            printf("allow\n");
            return 0;
        }
        fprintf(stderr, "exec blocked by GitHub App guard: %s\n", reason);
        return 2;
    }
    /* Sub-mode: --siso-native-selftest --classify [args...] */
    if (argc >= 3 && strcmp(argv[2], "--classify") == 0) {
        StrBuf owner;
        if (classify_call(argc - 2, argv + 2, &owner) && owner.len > 0) {
            printf("app:%s\n", owner.data);
        } else {
            printf("login\n");
        }
        sb_free(&owner);
        return 0;
    }

    /* Default self-test: fast in-process sanity assertions. */
    StrBuf owner;
    char *t1[] = {(char *)"gh", (char *)"pr", (char *)"view", (char *)"5",
                  (char *)"-R", (char *)"Acme/site"};
    if (!classify_call(6, t1, &owner) || strcmp(owner.data, "acme") != 0) {
        sb_free(&owner);
        fprintf(stderr, "selftest failed: classify read\n");
        return 1;
    }
    sb_free(&owner);

    char *t2[] = {(char *)"gh", (char *)"pr", (char *)"merge", (char *)"5",
                  (char *)"-R", (char *)"acme/site"};
    if (classify_call(6, t2, &owner)) {
        sb_free(&owner);
        fprintf(stderr, "selftest failed: classify write\n");
        return 1;
    }
    sb_free(&owner);

    const char *reason = "";
    char *g1[] = {(char *)"gh", (char *)"pr", (char *)"merge", (char *)"42"};
    if (check_exec_guard(4, g1, &reason)) {
        fprintf(stderr, "selftest failed: guard merge\n");
        return 1;
    }
    char *g2[] = {(char *)"gh", (char *)"pr", (char *)"view", (char *)"42"};
    if (!check_exec_guard(4, g2, &reason)) {
        fprintf(stderr, "selftest failed: guard view\n");
        return 1;
    }

    StrBuf api;
    if (!normalize_api_base("https://API.GITHUB.COM:443/", &api) ||
        strcmp(api.data, "https://api.github.com") != 0) {
        sb_free(&api);
        fprintf(stderr, "selftest failed: api normalization\n");
        return 1;
    }
    sb_free(&api);

    if (normalize_api_base("http://api.example.com", &api)) {
        sb_free(&api);
        fprintf(stderr, "selftest failed: insecure api allowed\n");
        return 1;
    }

    TokenCacheData tc;
    const char *sample_json =
        "{\"identity\":\"https://api.github.com|cid|42\",\"token\":\"tok\",\"expiresAtMs\":9999999999999}";
    if (!parse_token_cache_json(sample_json, strlen(sample_json), &tc) ||
        !tc.has_identity || !tc.has_token || !tc.has_expires ||
        strcmp(tc.identity.data, "https://api.github.com|cid|42") != 0 ||
        strcmp(tc.token.data, "tok") != 0) {
        token_cache_free(&tc);
        fprintf(stderr, "selftest failed: token json parse\n");
        return 1;
    }
    token_cache_free(&tc);

    printf("siso-gh-route-native ok (os=%s arch=%s version=%s)\n",
           SISO_OS_NAME, SISO_ARCH_NAME, SISO_NATIVE_VERSION);
    return 0;
}

/*
 * `siso-gh-route --version`: the real gh's version first, then ours. A wrapper script may exec this
 * binary by its own name, and that caller asked for gh's version, so gh's lines are never replaced.
 * Called as `gh`, this is not used at all and `gh --version` passes straight through.
 */
static bool called_as_gh(const char *argv0) {
    if (!argv0) return false;
    const char *slash = strrchr(argv0, '/');
    return strcmp(slash ? slash + 1 : argv0, "gh") == 0;
}

static int print_version(void) {
    StrBuf real_gh;
    if (find_real_gh(&real_gh)) {
        char *gh_argv[] = {real_gh.data, (char *)"--version", NULL};
        pid_t pid;
        if (posix_spawn(&pid, real_gh.data, NULL, NULL, gh_argv, environ) == 0) {
            int st;
            while (waitpid(pid, &st, 0) < 0 && errno == EINTR) {}
        }
        sb_free(&real_gh);
    }
    printf("siso-gh-route %s (os=%s arch=%s)\n", SISO_NATIVE_VERSION, SISO_OS_NAME, SISO_ARCH_NAME);
    return 0;
}

/* =========================================================================
 * main()
 * ========================================================================= */

int main(int argc, char **argv) {
    if (argc >= 2 && strcmp(argv[1], "--siso-native-selftest") == 0) {
        return run_selftest(argc, argv);
    }
    if (argc == 2 && strcmp(argv[1], "--version") == 0 && !called_as_gh(argv[0])) {
        return print_version();
    }

    StrBuf real_gh;
    if (!find_real_gh(&real_gh)) {
        fprintf(stderr, "siso-gh-route: no other gh on PATH\n");
        return 127;
    }

    /* Doors gate runs even when SISO_GH_ROUTE=off. */
    if (check_doors(argc, argv) != 0) {
        sb_free(&real_gh);
        return 1;
    }

    const char *mode = env_nonempty("SISO_GH_ROUTE");
    if (!mode) mode = "on";
    if (strcmp(mode, "off") == 0) {
        return exec_real_gh(&real_gh, argc, argv);
    }

    StrBuf routes_path;
    const char *env_routes = env_nonempty("SISO_GH_ROUTES");
    if (env_routes) {
        sb_init(&routes_path);
        sb_append_str(&routes_path, env_routes);
    } else {
        const char *xdg = env_nonempty("XDG_CONFIG_HOME");
        if (xdg) {
            path_join2(&routes_path, xdg, "siso-stack/gh-routes");
        } else {
            const char *home = getenv("HOME");
            path_join2(&routes_path, home ? home : "", ".config/siso-stack/gh-routes");
        }
    }

    RouteCmd rcmd = {NULL, 0};
    bool has_caller_token = (env_nonempty("GH_TOKEN") != NULL ||
                             env_nonempty("GITHUB_TOKEN") != NULL);
    bool has_route = false;
    if (!has_caller_token && routes_path.data && access(routes_path.data, R_OK) == 0) {
        has_route = pick_route(routes_path.data, argc, argv, &rcmd);
    }
    sb_free(&routes_path);

    if (strcmp(mode, "explain") == 0) {
        puts(has_route ? "app" : "login");
        route_cmd_free(&rcmd);
        sb_free(&real_gh);
        return 0;
    }

    if (!has_route || isatty(STDOUT_FILENO)) {
        route_cmd_free(&rcmd);
        count_route('l');
        return exec_real_gh(&real_gh, argc, argv);
    }

    /* Try zero-Node token cache fast-path when route invokes `siso-gh-app ... exec`. */
    StrBuf cached_token;
    sb_init(&cached_token);
    bool use_fast_token = false;
    AppFlags app_flags;
    if (try_parse_siso_gh_app_route(&rcmd, &app_flags)) {
        /* Enforce siso-gh-app's checkExecGuard() before touching policy or cached token. */
        char **guard_argv = (char **)malloc(((size_t)argc + 1) * sizeof(char *));
        if (guard_argv) {
            guard_argv[0] = real_gh.data;
            for (int i = 1; i < argc; i++) guard_argv[i] = argv[i];
            guard_argv[argc] = NULL;
            const char *guard_reason = "";
            bool allowed = check_exec_guard(argc, guard_argv, &guard_reason);
            free(guard_argv);
            if (allowed) {
                use_fast_token = resolve_cached_app_token(&app_flags, &cached_token);
            }
        }
    }

    StrBuf out_buf, err_buf;
    int status = 1;

    if (use_fast_token) {
        char **direct_argv = (char **)malloc(((size_t)argc + 1) * sizeof(char *));
        if (direct_argv) {
            direct_argv[0] = real_gh.data;
            for (int i = 1; i < argc; i++) direct_argv[i] = argv[i];
            direct_argv[argc] = NULL;
            status = run_captured_child(direct_argv, cached_token.data, &out_buf, &err_buf);
            free(direct_argv);
        } else {
            sb_init(&out_buf);
            sb_init(&err_buf);
        }
        sb_secure_free(&cached_token);
    } else {
        sb_secure_free(&cached_token);
        size_t total = rcmd.argc + (size_t)argc;
        char **cmd_argv = (char **)malloc((total + 1) * sizeof(char *));
        if (cmd_argv) {
            size_t k = 0;
            for (size_t i = 0; i < rcmd.argc; i++) cmd_argv[k++] = rcmd.argv[i];
            cmd_argv[k++] = real_gh.data;
            for (int i = 1; i < argc; i++) cmd_argv[k++] = argv[i];
            cmd_argv[k] = NULL;
            status = run_captured_child(cmd_argv, NULL, &out_buf, &err_buf);
            free(cmd_argv);
        } else {
            sb_init(&out_buf);
            sb_init(&err_buf);
        }
    }

    route_cmd_free(&rcmd);

    if (should_fallback_to_login(status, &out_buf, &err_buf)) {
        count_route('f');
        sb_free(&out_buf);
        sb_free(&err_buf);
        return exec_real_gh(&real_gh, argc, argv);
    }

    count_route('a');
    /* Ignore SIGPIPE while flushing stdout/stderr so write failures map cleanly to status=1. */
    signal(SIGPIPE, SIG_IGN);
    if (out_buf.len > 0 && !write_all(STDOUT_FILENO, out_buf.data, out_buf.len)) {
        status = 1;
    }
    if (err_buf.len > 0) {
        (void)write_all(STDERR_FILENO, err_buf.data, err_buf.len);
    }

    sb_free(&out_buf);
    sb_free(&err_buf);
    sb_free(&real_gh);
    return status;
}
