// SISO Agents: start COMMAND as a child, pass its signals on, end as it ended. Nothing else.
//
// macOS asks about protected folders, disks, the microphone and the like in the name of the program launchd started, and ties
// the answer to that program's exact contents. Agent hosts and mac-agent-job change with every update, so every update would
// ask again, and an unanswered question can keep every program on the Mac from listing a disk. This is that program instead.
// siso-agents-app builds it once and never again, so the owner answers once.
//
// So don't change this file: a changed copy loses every permission. What is new belongs in the command it starts.
#include <errno.h>
#include <signal.h>
#include <spawn.h>
#include <stdio.h>
#include <string.h>
#include <sys/wait.h>
#include <unistd.h>

extern char **environ;
static volatile sig_atomic_t kid;
static void pass_on(int sig) { kill((pid_t)kid, sig); }

int main(int argc, char **argv) {
    if (argc < 2) { fprintf(stderr, "usage: SISO Agents COMMAND [ARGS...]\n"); return 2; }
    int passed[] = {SIGTERM, SIGINT, SIGHUP, SIGQUIT, SIGUSR1, SIGUSR2};
    sigset_t held, before;
    sigemptyset(&held);
    for (int i = 0; i < 6; i++) sigaddset(&held, passed[i]);
    sigprocmask(SIG_BLOCK, &held, &before);  // a signal that comes while the command starts waits for it
    posix_spawnattr_t a; posix_spawnattr_init(&a);
    posix_spawnattr_setsigmask(&a, &before);
    posix_spawnattr_setflags(&a, POSIX_SPAWN_SETSIGMASK);
    pid_t pid;
    int why = posix_spawnp(&pid, argv[1], NULL, &a, argv + 1, environ), st;
    if (why) { fprintf(stderr, "SISO Agents: cannot run %s: %s\n", argv[1], strerror(why)); return why == ENOENT ? 127 : 126; }
    kid = pid;
    for (int i = 0; i < 6; i++) signal(passed[i], pass_on);
    sigprocmask(SIG_SETMASK, &before, NULL);
    while (waitpid(pid, &st, 0) < 0) if (errno != EINTR) return 71;
    if (!WIFSIGNALED(st)) return WEXITSTATUS(st);
    signal(WTERMSIG(st), SIG_DFL);
    kill(getpid(), WTERMSIG(st));
    return 128 + WTERMSIG(st);
}
