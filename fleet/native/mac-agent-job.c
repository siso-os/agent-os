// mac-agent-job: run one command in its own Interactive launchd job.  mac-agent-job COMMAND [ARGS...]
//
// Why: macOS shares processor time between groups of programs, and one launchd job is one group (xnu coalition.c,
// doc/scheduler/sched_clutch_edge.md). Every agent one desktop app starts shares that app's single group, so on a busy Mac a
// 74 ms sum took 527 ms inside an agent and 78 ms outside (22 Dec 2026).
//
// How: this program stays as the starter's child and starts a second copy of itself (--serve) through launchd. It hands that
// copy its input, output, folder, environment and limits over a private socket, so nothing secret reaches a file or a
// command line. The copy runs COMMAND, passes signals to its whole process group and reports how it ended.
// If launchd can't start the job, COMMAND runs right here as before. A failure after the hand-over never runs it twice.
//
// File access: macOS asks about protected folders and disks in the name of the program launchd started. That is "SISO Agents.app"
// (siso-agents.c), which never changes, so what the owner allows it covers every version of this file. Without Full Disk Access every
// such folder an agent opened put a question on the Mac's screen, and while those waited no program could list a disk.
// So the copy first opens a file only that access opens, which macOS refuses
// without asking, and without it COMMAND runs right here.
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <spawn.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/event.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>
#include <mach-o/dyld.h>

#ifndef NEEDS_ACCESS  // the tests put an ordinary file here
#define NEEDS_ACCESS "/Library/Application Support/com.apple.TCC/TCC.db"
#endif
#ifndef FRONT  // and their own copy of the app here
#define FRONT "/Applications/SISO Agents.app/Contents/MacOS/SISO Agents"
#endif

extern char **environ;
enum { START_MS = 5000, STOP_MS = 5000 };
struct head { uint32_t argc, envc, bytes; mode_t mask; int nice; struct rlimit lim[RLIM_NLIMITS]; };
static int wake[2];
static void on_signal(int s) { unsigned char b = (unsigned char)s; ssize_t n = write(wake[1], &b, 1); (void)n; }

static int full(int fd, void *p, size_t n, int out) {
    for (char *c = p; n;) {
        ssize_t k = out ? write(fd, c, n) : read(fd, c, n);
        if (k < 0 && errno == EINTR) continue;
        if (k <= 0) return -1;
        c += k; n -= (size_t)k;
    }
    return 0;
}
static void quiet(int fd) { int n = open("/dev/null", O_RDWR); if (n >= 0) { dup2(n, fd); if (n > 2) close(n); } }
static int launchctl(char *a, char *b, char *c) {
    char *v[] = {"/bin/launchctl", a, b, c, NULL};
    posix_spawn_file_actions_t f; posix_spawn_file_actions_init(&f);
    for (int i = 0; i < 3; i++) posix_spawn_file_actions_addopen(&f, i, "/dev/null", O_RDWR, 0);
    pid_t p; int st = -1;
    if (posix_spawn(&p, v[0], &f, NULL, v, environ)) return -1;
    while (waitpid(p, &st, 0) < 0 && errno == EINTR) {}
    return st;
}

// The launchd side: take the hand-over, run the command, report how it ended, then remove this job.
static int serve(const char *path, const char *label) {
    struct sockaddr_un a = {.sun_family = AF_UNIX};
    strlcpy(a.sun_path, path, sizeof a.sun_path);
    signal(SIGPIPE, SIG_IGN);
    int s = socket(AF_UNIX, SOCK_STREAM, 0), fds[3], st = 0;
    if (s < 0 || connect(s, (struct sockaddr *)&a, sizeof a)) return 1;
    fcntl(s, F_SETFD, FD_CLOEXEC);
    int access = open(NEEDS_ACCESS, O_RDONLY | O_CLOEXEC); unsigned char ready = access >= 0;
    if (access >= 0) close(access);
    if (full(s, &ready, 1, 1) || !ready) return 1;
    struct head h; struct iovec io = {&h, sizeof h};
    char ctl[CMSG_SPACE(sizeof fds)];
    struct msghdr m = {.msg_iov = &io, .msg_iovlen = 1, .msg_control = ctl, .msg_controllen = sizeof ctl};
    ssize_t got = recvmsg(s, &m, MSG_WAITALL);
    struct cmsghdr *c = CMSG_FIRSTHDR(&m);
    if (got != sizeof h || !c || c->cmsg_type != SCM_RIGHTS || c->cmsg_len != CMSG_LEN(sizeof fds)) return 1;
    memcpy(fds, CMSG_DATA(c), sizeof fds);
    char *buf = malloc(h.bytes), **argv = calloc(h.argc + 1, sizeof *argv), **env = calloc(h.envc + 1, sizeof *env);
    if (!buf || !argv || !env || full(s, buf, h.bytes, 0)) return 1;
    char *p = buf, *cwd = p; p += strlen(p) + 1;
    for (uint32_t i = 0; i < h.argc; i++, p += strlen(p) + 1) argv[i] = p;
    for (uint32_t i = 0; i < h.envc; i++, p += strlen(p) + 1) env[i] = p;
    pid_t kid = fork();
    if (kid == 0) {
        setpgid(0, 0);
        for (int i = 0; i < 3; i++) dup2(fds[i], i);
        for (int i = 0; i < 3; i++) if (fds[i] > 2) close(fds[i]);
        for (int i = 0; i < RLIM_NLIMITS; i++) setrlimit(i, &h.lim[i]);
        umask(h.mask); setpriority(PRIO_PROCESS, 0, h.nice); signal(SIGPIPE, SIG_DFL);
        environ = env;
        if (chdir(cwd) == 0) execvp(argv[0], argv);
        int why = errno;
        dprintf(2, "mac-agent-job: cannot run %s: %s\n", argv[0], strerror(why));
        _exit(why == ENOENT ? 127 : 126);
    }
    for (int i = 0; i < 3; i++) { quiet(i); if (fds[i] > 2) close(fds[i]); }
    setpgid(kid, kid);
    int q = kqueue(); struct kevent ev[2], e;
    EV_SET(&ev[0], s, EVFILT_READ, EV_ADD, 0, 0, NULL);
    EV_SET(&ev[1], kid, EVFILT_PROC, EV_ADD, NOTE_EXIT, 0, NULL);
    kevent(q, ev, 1, NULL, 0, NULL);
    int watching = kevent(q, &ev[1], 1, NULL, 0, NULL) == 0, done = kid < 0, dying = 0;
    while (!done) {
        struct timespec t = {watching && !dying ? 3600 : 0, 200000000};
        int n = kevent(q, NULL, 0, &e, 1, &t);
        if (n > 0 && e.filter == EVFILT_READ) {
            unsigned char sig;
            if (read(s, &sig, 1) == 1) killpg(kid, sig);
            else {  // the starter is gone (killed outright), so stop everything it started
                EV_SET(&ev[0], s, EVFILT_READ, EV_DELETE, 0, 0, NULL); kevent(q, ev, 1, NULL, 0, NULL);
                killpg(kid, SIGTERM); dying = 1;
            }
        }
        if (dying && dying++ > STOP_MS / 200) killpg(kid, SIGKILL);
        done = waitpid(kid, &st, WNOHANG) == kid;
    }
    full(s, &st, sizeof st, 1); close(s);
    char target[128]; snprintf(target, sizeof target, "gui/%u/%s", getuid(), label);
    launchctl("bootout", target, NULL);
    return 0;
}

static int listen_and_start(char *dir, const char *self) {  // the connected socket, or -1 if launchd didn't start the job
    char sock[80], plist[80], label[64], dom[32];
    snprintf(sock, sizeof sock, "%s/s", dir); snprintf(plist, sizeof plist, "%s/j.plist", dir);
    snprintf(label, sizeof label, "com.siso.agent.%d.%s", getpid(), dir + strlen(dir) - 6);
    snprintf(dom, sizeof dom, "gui/%u", getuid());
    struct sockaddr_un a = {.sun_family = AF_UNIX};
    strlcpy(a.sun_path, sock, sizeof a.sun_path);
    int l = socket(AF_UNIX, SOCK_STREAM, 0), s = -1; FILE *f = fopen(plist, "w");
    if (f && l >= 0 && !strpbrk(self, "<&>") && !bind(l, (struct sockaddr *)&a, sizeof a) && !listen(l, 1)) {
        fcntl(l, F_SETFD, FD_CLOEXEC);
        // AbandonProcessGroup: a server an agent leaves running today keeps running, as it would without this job.
        fprintf(f, "<plist version=\"1.0\"><dict><key>Label</key><string>%s</string><key>ProgramArguments</key><array>"
                "%s<string>%s</string><string>--serve</string><string>%s</string><string>%s</string></array>"
                "<key>RunAtLoad</key><true/><key>ProcessType</key><string>Interactive</string>"
                "<key>AbandonProcessGroup</key><true/></dict></plist>\n", label,
                access(FRONT, X_OK) ? "" : "<string>" FRONT "</string>", self, sock, label);
        fclose(f); f = NULL;
        struct pollfd w = {l, POLLIN, 0}; uid_t u; gid_t g; unsigned char ready = 0;
        if (launchctl("bootstrap", dom, plist) == 0 && poll(&w, 1, START_MS) == 1) s = accept(l, NULL, NULL);
        w.fd = s;
        if (s >= 0 && (getpeereid(s, &u, &g) || u != getuid() || poll(&w, 1, START_MS) != 1 || full(s, &ready, 1, 0) || !ready)) { close(s); s = -1; }
        if (s < 0) { char t[128]; snprintf(t, sizeof t, "%s/%s", dom, label); launchctl("bootout", t, NULL); }
    }
    if (f) fclose(f);
    if (l >= 0) close(l);
    unlink(sock); unlink(plist); rmdir(dir);
    return s;
}

int main(int argc, char **argv) {
    if (argc == 4 && !strcmp(argv[1], "--serve")) return serve(argv[2], argv[3]);
    if (argc == 2 && !strcmp(argv[1], "--version")) { puts("mac-agent-job 1"); return 0; }
    if (argc < 2) { fprintf(stderr, "usage: mac-agent-job COMMAND [ARGS...]\n"); return 2; }
    char self[1024], real[1024], dir[] = "/tmp/siso-job.XXXXXX", cwd[4096]; uint32_t n = sizeof self;
    int s = -1;
    if (!_NSGetExecutablePath(self, &n) && realpath(self, real) && getcwd(cwd, sizeof cwd) && mkdtemp(dir))
        s = listen_and_start(dir, real);
    if (s < 0) { execvp(argv[1], argv + 1); perror(argv[1]); return errno == ENOENT ? 127 : 126; }

    signal(SIGPIPE, SIG_IGN);
    struct head h = {.argc = (uint32_t)argc - 1, .bytes = (uint32_t)strlen(cwd) + 1, .nice = getpriority(PRIO_PROCESS, 0)};
    umask(h.mask = umask(0));
    for (int i = 0; i < RLIM_NLIMITS; i++) getrlimit(i, &h.lim[i]);
    for (int i = 1; i < argc; i++) h.bytes += (uint32_t)strlen(argv[i]) + 1;
    for (char **e = environ; *e; e++, h.envc++) h.bytes += (uint32_t)strlen(*e) + 1;
    char *buf = malloc(h.bytes), *p = buf;
    if (!buf) return 71;
    p = stpcpy(p, cwd) + 1;
    for (int i = 1; i < argc; i++) p = stpcpy(p, argv[i]) + 1;
    for (char **e = environ; *e; e++) p = stpcpy(p, *e) + 1;
    int fds[3] = {0, 1, 2}, st = 0; char ctl[CMSG_SPACE(sizeof fds)] = {0};
    struct iovec io = {&h, sizeof h};
    struct msghdr m = {.msg_iov = &io, .msg_iovlen = 1, .msg_control = ctl, .msg_controllen = sizeof ctl};
    struct cmsghdr *c = CMSG_FIRSTHDR(&m);
    c->cmsg_level = SOL_SOCKET; c->cmsg_type = SCM_RIGHTS; c->cmsg_len = CMSG_LEN(sizeof fds);
    memcpy(CMSG_DATA(c), fds, sizeof fds);
    if (pipe(wake)) return 71;
    int pass[] = {SIGTERM, SIGINT, SIGHUP, SIGQUIT, SIGUSR1, SIGUSR2};
    for (int i = 0; i < 6; i++) signal(pass[i], on_signal);
    if (sendmsg(s, &m, 0) != sizeof h || full(s, buf, h.bytes, 1)) return 71;
    for (int i = 0; i < 3; i++) quiet(i);  // only the command holds the pipes now, so its end is seen as the end
    free(buf);
    for (struct pollfd w[2] = {{s, POLLIN, 0}, {wake[0], POLLIN, 0}};;) {
        if (poll(w, 2, -1) < 0) continue;
        unsigned char sig;
        if (w[1].revents && read(wake[0], &sig, 1) == 1) full(s, &sig, 1, 1);
        if (!w[0].revents) continue;
        if (full(s, &st, sizeof st, 0)) return 71;
        if (!WIFSIGNALED(st)) return WEXITSTATUS(st);
        signal(WTERMSIG(st), SIG_DFL);
        struct rlimit none = {0, 0}; setrlimit(RLIMIT_CORE, &none);
        kill(getpid(), WTERMSIG(st)); pause();
    }
}
