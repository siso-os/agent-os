# runtime/voice

A macOS dictation app: hold a key, speak, and cleaned-up text lands in the active application. A fork of FreeFlow by Zach Latta (MIT, see `LICENSE`).

- Build it with `make`, check it with `make check`. Both need macOS and Xcode.
- It calls a speech provider with the user's own key, which it keeps in the Keychain. Never write a key to disk or a log.
- Nothing outside this folder imports it.
