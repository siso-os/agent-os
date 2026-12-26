# SISO Agent OS — 20-second Light Hero Walkthrough (Charmbracelet VHS v2, MIT)
# Beat sheet: 0-5s Task OS -> 5-10s Fleet Leases -> 10-15s Check & Zero-Poll Lander -> 15-20s Live Status & MIT
Output .out/hero-light.mp4

Set Shell "bash"
Set FontFamily "JetBrains Mono"
Set FontSize 20
Set Width 1280
Set Height 720
Set Padding 24
Set Framerate 30
Set TypingSpeed 35ms
Set Theme "Catppuccin Latte"

Hide
Type "export PS1='$ ' SISO_OVERLAY=0 NODE_OPTIONS=--disable-warning=ExperimentalWarning TASK_OS_HOUSES=/tmp/vhs-demo/houses.json; rm -rf /tmp/vhs-demo /tmp/vhs-leases.db; clear"
Enter
Sleep 300ms
Show

# Beat 1 (0:00-0:05): Surface dropped work cleanly with Task OS
Type "bin/agent-os tasks init demo /tmp/vhs-demo >/dev/null && bin/agent-os tasks --house demo add 'Eliminate GitHub PR polling' --priority P0 >/dev/null && bin/agent-os tasks --house demo ready"
Enter
Sleep 3.5s

# Beat 2 (0:05-0:10): Claim file leases cleanly to stop edit collisions
Type "bin/agent-os lease --db /tmp/vhs-leases.db claim --owner worker-1 --repo example/app --paths src/auth.ts && bin/agent-os lease --db /tmp/vhs-leases.db list"
Enter
Sleep 3.5s

# Beat 3 (0:10-0:15): Offline repo/privacy wall + zero-poll lander CLI
Type "python3 bin/check-repo.py && bin/ship --help | head -n 5"
Enter
Sleep 3.5s

# Beat 4 (0:15-0:20): Honest live receipts + PENDING 40-job eval + MIT boundary
Type "bin/agent-os status"
Enter
Sleep 4.5s
