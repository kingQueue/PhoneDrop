# PhoneDrop

Scan a QR code on your computer with your phone, pick files, tap Send, and leave the phone on the
desk. The files go straight over your own Wi-Fi and end up as one zip in `Downloads/PhoneDrop`.
Nothing goes through the internet, and nothing needs installing on the phone.

## Download

| Computer | File |
|---|---|
| Windows | [PhoneDrop-Windows.exe](https://github.com/kingQueue/PhoneDrop/releases/latest/download/PhoneDrop-Windows.exe) |
| Mac with an Apple chip (M1 or newer) | [PhoneDrop-Mac-AppleSilicon.zip](https://github.com/kingQueue/PhoneDrop/releases/latest/download/PhoneDrop-Mac-AppleSilicon.zip) |
| Mac with an Intel chip | [PhoneDrop-Mac-Intel.zip](https://github.com/kingQueue/PhoneDrop/releases/latest/download/PhoneDrop-Mac-Intel.zip) |
| Chromebook with an Intel or AMD chip | [PhoneDrop-Chromebook-Intel.tar.gz](https://github.com/kingQueue/PhoneDrop/releases/latest/download/PhoneDrop-Chromebook-Intel.tar.gz) |
| Chromebook with an ARM chip | [PhoneDrop-Chromebook-ARM.tar.gz](https://github.com/kingQueue/PhoneDrop/releases/latest/download/PhoneDrop-Chromebook-ARM.tar.gz) |

The apps are not code-signed, so Windows and macOS warn you the first time. The source and the
build steps are in this repository, and `SHA256SUMS.txt` on the release page lists the checksums.

**Windows:** open the file. If SmartScreen appears, choose More info, then Run anyway. If Windows
Firewall asks, allow it on the kind of network you are on (tick both Private and Public if unsure).

**Mac:** unzip and open `PhoneDrop`. When macOS blocks it, go to System Settings > Privacy &
Security and choose Open Anyway. If macOS asks about incoming connections, choose Allow.

**Chromebook:** needs the Linux environment (Settings > About ChromeOS > Developers). School or
work Chromebooks may have it switched off.

1. In the Files app, move the download into "Linux files".
2. In Settings > About ChromeOS > Developers > Linux > Port forwarding, add port 8899 (TCP) and
   turn it on. ChromeOS turns it off again after a restart.
3. In the Linux Terminal, run `tar xzf PhoneDrop-Chromebook-*.tar.gz && ./PhoneDrop`.
4. Type the Chromebook's Wi-Fi address into the page when it asks.

Files are saved under "Linux files". To use the normal Downloads folder, right-click Downloads in
the Files app, choose "Share with Linux", and start PhoneDrop again.

## Run from source

Needs Python 3.8 or newer and nothing else. On Windows, double-click
`Start PhoneDrop (Windows).bat`. On a Mac or Chromebook, run `sh start-mac-or-chromebook.sh`.

## Mark up a picture

After photos arrive, choose "Mark up pictures" on the computer's page, or open the markup page and
drop in any picture. Draw on it, and write a note for each numbered mark. This is meant for things
like corrections to a 3D print.

- **Claude or ChatGPT in the browser or app:** Copy picture, paste it into the chat, then Copy notes
  and paste those too. The notes are also written under the picture.
- **Claude Code or Codex in a terminal:** Save picture, then Copy notes. The copied text includes where
  the picture is saved, so the tool can open it.

Nothing is uploaded by PhoneDrop itself. Marked pictures are saved in a "Marked up" folder, and the
original photo is never changed. If an iPhone photo (HEIC) will not open, set Settings > Camera >
Formats to Most Compatible on the iPhone, or use Safari on a Mac.

## Good to know

- Keep the PhoneDrop page open on the phone. It keeps the screen on, but pressing the power button
  or switching apps pauses the transfer. It carries on where it stopped when you return to the page.
- To save somewhere else, choose Change folder on the computer's page. PhoneDrop remembers it.
- On the computer's page, click the folder location to open it, or a finished zip's name to find
  that file. A Chromebook opens the folder without selecting the file.
- The zip is read back and checked before the unzipped files are deleted. If anything is wrong, or
  the disk is too full, the files are left unzipped. Making a zip briefly needs about twice the space.
- Photos, videos and music are already compressed, so zipping them saves almost nothing. Documents
  and other files usually shrink.
- Take as long as you like to choose files: the QR code works for as long as PhoneDrop is open.
  Closing and reopening it within 24 hours keeps the same code.
- Anyone who has the code and is on your Wi-Fi can send you files while PhoneDrop is open. To force
  a new code, delete `.phonedrop.json` from your home folder and restart. This also forgets the
  chosen folder. Traffic is not encrypted beyond your Wi-Fi's own
  encryption, so don't use it on public Wi-Fi.
- Options: `--folder PATH` (for one run), `--port NUMBER`, `--no-browser`.

Run the tests with `python test_phonedrop.py`. Pushing a tag such as `v1.0.1` builds all the apps and
publishes a release.
