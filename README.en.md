# GovoRun — offline speech-to-text and dictation for Windows

[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Windows 10/11 x64](https://img.shields.io/badge/Windows-10%2F11%20x64-0078D6?logo=windows)](https://github.com/L7k-set/GovoRun)
[![Offline](https://img.shields.io/badge/Offline-100%25-brightgreen)](PRIVACY.md)
[![Version](https://img.shields.io/badge/version-0.1.0-blue)](https://github.com/L7k-set/GovoRun/releases)

**GovoRun** is a local, offline speech-to-text and dictation app for Windows.
Hold a hotkey, speak, release — the text appears at the cursor. No cloud, no
account, no telemetry. Russian and English speech is recognised locally by
**GigaAM v3 e2e RNNT (ONNX int8)**.

[Download for Windows](https://github.com/L7k-set/GovoRun/releases/latest) ·
[Русская версия](README.md) ·
[Privacy](#privacy) ·
[Features](#features)

| General | Hotkeys |
|---|---|
| ![General](assets/general.png) | ![Hotkeys](assets/hotkeys.png) |

| Text and replacements | Pasting |
|---|---|
| ![Text](assets/text.png) | ![Pasting](assets/pasting.png) |

| Dictionary | First-run wizard |
|---|---|
| ![Dictionary](assets/dictionary.png) | ![Wizard](assets/wizard.png) |

### Demo

![GovoRun demo](assets/demo.gif)

## Features

| Feature | Details |
|---|---|
| Fully offline | Audio and text never leave the machine |
| Russian + English | Handles mixed technical terms |
| Insert at cursor | Works in the active window |
| Hotkeys | F9, F1–F24, Ctrl/Alt + key, or a mouse button |
| Punctuation and numbers | The model produces formatted text |
| Custom replacements | User dictionary for names and terms |
| Filler cleanup | Removes «э-э», «мм», «ну», «типа», «как бы» |
| Optional history | Off by default, stored locally |
| Portable and installer | No administrator rights required |

## Comparison

Snapshot of public READMEs and releases as of **2026-11-28**. The table is
static; other projects may have changed since then. It is not a ranking — each
project targets a different workflow.

| Criterion | GovoRun 0.1.0 | Giga Pisar | ArcanaGlyph | GigaAMGUI |
|---|---|---|---|---|
| Platform | Windows 10/11 x64 | Windows 10/11; separate macOS build | Linux, Windows | Windows, macOS, Linux |
| Primary workflow | Push-to-talk dictation into the active window | Push-to-talk dictation | Voice typing into the active window | File transcription, Live, diarization |
| Engine | GigaAM v3 ONNX int8 | GigaAM v3, CPU | GigaAM v3, Whisper, Vosk, Qwen3-ASR | MLX, ONNX, PyTorch; v3/v4/multilingual |
| Model included | Yes, in portable ZIP and installer | Downloaded on first run | Downloaded on first run | Regular and offline builds |
| Start recording | F9, F1–F24, Ctrl/Alt + key, 3 mouse buttons | Hold key | Configurable hotkey | Not push-to-talk |
| Mouse as PTT | Yes: X1, X2, middle | Not stated in public README | Not stated in public README | Not the primary workflow |
| Custom replacement dictionary | 232 built-in entries + custom JSON | Not stated in public README | Not stated in public README | Not stated in public README |
| Filler cleanup | Yes | Not stated in public README | Yes | Not the primary workflow |
| Punctuation and numbers | E2E model | GigaAM v3 engine | Engine-dependent | Engine-dependent |
| History | Optional, local | Optional last take | Built-in history | Journal and result files |
| Network | Only explicit model download button | Model, updates, optional cloud Brain | Model download | Model downloads, optional LLM |
| Delivery | Portable + installer | Installer | Windows installer / Linux packages | Portable, offline, CLI/API |
| License | MIT | MIT per README | MIT per README | MIT |

Sources: [Giga Pisar](https://github.com/moznoazachem/giga-pisar-win),
[ArcanaGlyph](https://github.com/py-art/arcanaglyph),
[GigaAMGUI](https://github.com/dubr1k/GigaAMGUI).

### GovoRun strengths

- **One focused workflow:** hold, speak, insert text at the cursor.
- **Three mouse buttons as PTT.**
- **A 232-entry replacement dictionary** plus custom JSON.
- **Model bundled with the release:** no first-run model download for the
  portable ZIP or installer.
- **Strict hotkey validation:** unsafe system/editing combinations are rejected.
- **No cloud LLM path:** network is used only by the explicit model download
  button when the model is missing.
- **Two delivery formats:** portable ZIP and per-user installer.

## Quick start

### Portable

1. Download `GovoRun-portable.zip` from the
   [latest release](https://github.com/L7k-set/GovoRun/releases/latest).
2. Verify SHA256 against `SHA256SUMS.txt`.
3. Extract to a writable folder, for example `D:\GovoRun`.
4. Run `GovoRun.exe`.
5. Complete the first-run wizard.

The model is included in `models/gigaam-v3-onnx-int8/`.

### Installer

Download `GovoRun-Setup-x64-0.1.0.exe` from the
[release](https://github.com/L7k-set/GovoRun/releases/latest) and run it.
It installs per user and does not require UAC.

| | Portable | Installer |
|---|---|---|
| Administrator rights | No | No |
| Data location | app folder | `%APPDATA%\GovoRun` |
| Model | included in ZIP | included in install folder |
| Uninstall | delete the folder | Apps & Features |

Windows SmartScreen may warn about the unsigned executable on first launch.
Choose **More info → Run anyway**. This is expected for the beta.

## Hotkeys

- **F9** — hold to talk.
- **mouse_x1**, **mouse_x2**, **mouse_middle** — hold to talk.
- **F1–F24**, **Ctrl/Alt + key**, or a mouse button — configurable.
- **Ctrl+Alt+Q** — quit.
- Left click on the tray icon — toggle dictation.

Unsafe system and editing combinations are rejected: `Ctrl+C/V/X/Z/Y/A/S/W/Q`,
`Alt+F4`, `Ctrl+F4`, `Alt+Tab`, `Ctrl+Alt+Delete`, `Alt+Space`, and the service
actions `Ctrl+Alt+C/Q`.

## Privacy

- no telemetry, account, or background sync;
- audio is processed locally and is not stored;
- recognised text is not written to logs;
- history is off by default;
- no outbound connections at startup;
- the only network action is the explicit **Download model** button.

See [PRIVACY.md](PRIVACY.md).

## Limitations

- Beta software: recognition errors and insertion into the wrong window are possible.
- The executable is currently unsigned; SmartScreen may warn.
- Windows 11 x64 is the tested platform; Windows 10 is not fully guaranteed.
- Windows only; Linux and macOS are not supported.
- Global hotkeys use a Windows keyboard hook.

## Development

Windows 10/11 and Python 3.10+ (tested on 3.12):

```bat
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe app.py
```

Check the model:

```bat
.venv\Scripts\python.exe scripts\check_model.py --quick
```

`GOVORUN_MODEL_DIR` overrides the model path.

## Contributing and security

- [CONTRIBUTING.md](CONTRIBUTING.md)
- [SECURITY.md](SECURITY.md)
- [CHANGELOG.md](CHANGELOG.md)
- [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)

## License and documents

- [LICENSE](LICENSE) — MIT;
- [PRIVACY.md](PRIVACY.md);
- [DISCLAIMER.md](DISCLAIMER.md);
- [BETA_TERMS.md](BETA_TERMS.md);
- [THIRD_PARTY_NOTICES.txt](THIRD_PARTY_NOTICES.txt);
- [SOURCE_OFFER.txt](SOURCE_OFFER.txt);
- [TRADEMARKS.md](TRADEMARKS.md).

GigaAM v3 is MIT-licensed (SaluteDevices); the ONNX export is by istupakov
(MIT). GovoRun is not affiliated with Sber, SaluteDevices, the GigaAM team, or
Hugging Face.

---

**Free. © 2026 L7k. Version 0.1.0, 2026-11-28.**
Contact: [GovoRun_L7k@proton.me](mailto:GovoRun_L7k@proton.me).
