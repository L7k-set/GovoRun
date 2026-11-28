# GovoRun — offline speech-to-text and dictation for Windows

[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Windows 10/11 x64](https://img.shields.io/badge/Windows-10%2F11%20x64-0078D6?logo=windows)](https://github.com/L7k-set/GovoRun)
[![Offline](https://img.shields.io/badge/Offline-100%25-brightgreen)](PRIVACY.md)
[![Version](https://img.shields.io/badge/version-0.1.0-blue)](https://github.com/L7k-set/GovoRun/releases)

**GovoRun** is a local, offline speech-to-text and dictation app for Windows.
Hold a hotkey, speak, release — the text appears at the cursor. No cloud, no
account, no telemetry. Russian and English speech is recognised locally by
**GigaAM v3 e2e RNNT (ONNX int8)**.

[Download installer for Windows](https://github.com/L7k-set/GovoRun/releases/latest/download/GovoRun-Setup-x64-0.1.0.exe) ·
[Portable ZIP](https://github.com/L7k-set/GovoRun/releases/latest/download/GovoRun-portable.zip) ·
[Русская версия](README.md)

<sub>Windows 10/11 x64 · 197 MB · version 0.1.0 · installer recommended</sub>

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

### Installer — recommended

1. [Download `GovoRun-Setup-x64-0.1.0.exe`](https://github.com/L7k-set/GovoRun/releases/latest/download/GovoRun-Setup-x64-0.1.0.exe)
   and run it.
2. If Windows SmartScreen appears, choose **More info → Run anyway**.
3. Complete the wizard: choose a microphone, keep **F9**, finish. Then open any
   window, hold **F9**, speak, release.

The model is **bundled with the installer**; no separate model download is
needed. The installer is per-user and does not require UAC. It creates a Start
Menu shortcut; the desktop shortcut is optional. It does not create autostart;
that can be enabled in the wizard or settings.

The wizard shows a microphone level. The microphone check does not block
completion. If the level is zero, check **Windows Settings → Privacy →
Microphone**. The installer does not show a separate UAC or "allow microphone"
prompt.

### Portable — for a USB drive

<details>
<summary>Run without installation</summary>

1. Download `GovoRun-portable.zip`.
2. Extract to a writable folder, for example `D:\GovoRun`.
3. Run `GovoRun.exe`.

The model is inside the archive. Settings, history and logs stay in the app
folder. See [File verification](#file-verification-advanced).

</details>

### If Windows warns

The installer is currently unsigned, so SmartScreen may show **"Windows
protected your PC"**:

1. **More info**
2. **Run anyway**

Do not disable SmartScreen or run files from untrusted sources.

## File verification (advanced)

Compare SHA256 with `SHA256SUMS.txt`:

```powershell
Get-FileHash .\GovoRun-Setup-x64-0.1.0.exe -Algorithm SHA256
Get-FileHash .\GovoRun-portable.zip -Algorithm SHA256
```

This is optional and not required to install.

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
