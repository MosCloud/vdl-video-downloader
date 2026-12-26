# vdl · Video Downloader & Verifier

[简体中文](README.md) · **English**

**One command. Download with confidence.** Give vdl a page URL in your terminal. It finds videos on the page, downloads your selection, and checks the saved files locally. It also accepts HLS (`.m3u8`), DASH (`.mpd`), and direct video URLs.

```sh
vdl 'URL'
```

Replace `URL` with your link and keep the quotes. Review the video, quality, and destination. Press **Enter** to download or `q` to cancel. Files go to `~/Downloads` by default.

[Installation](#installation) · [Common commands](#common-commands) · [Batch downloads](#batch-downloads-and-retries) · [Resume and verify](#resuming-and-verifying-downloads) · [FAQ](#faq)

## Installation

The full installation requires **Python 3.11+**. The steps below use macOS. Download or clone the repository, then run these commands in the project directory.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -c 'import static_ffmpeg; static_ffmpeg.add_paths()'
./vdl --doctor
```

This installs FFmpeg and ffprobe for merging and verification. Once the checks pass, run `./vdl 'URL'` from the project directory. No configuration file is required.

<details>
<summary>Use <code>vdl</code> from any directory</summary>

Run these commands from the project directory to create a symbolic link. Keep `vdl`, `vdl.py`, `vdl_core/`, and `.venv/` together in that directory.

```sh
mkdir -p "$HOME/.local/bin"
ln -s "$PWD/vdl" "$HOME/.local/bin/vdl"
export PATH="$HOME/.local/bin:$PATH"
vdl --doctor
```

If a new terminal cannot find `vdl`, add the `export` line to your shell configuration file, such as `~/.zshrc`.

</details>

## Common commands

The download preview appears only for a single URL with no options in an interactive terminal. **The prompts and help text are in Chinese.** Press `1` to choose a quality when available or `3` to change the destination. On pages with multiple videos, press Enter (`回车`) for the current video, `v` to select several, or `a` to select all.

**Download options, multiple URLs, pipes, and redirection skip the preview.** Run these examples from the project directory.

| Task | Command |
|---|---|
| List videos and quality options without downloading | `./vdl 'URL' --info` |
| Skip the preview and use the defaults | `./vdl 'URL' --yes` |
| Choose a quality up to 720p and save to a folder | `./vdl 'URL' -q 720 -o ./videos/` |
| Download videos 1 and 3 through 5 on the page | `./vdl 'URL' --candidate 1,3-5` |
| Download all videos on the page | `./vdl 'URL' --all` |
| Check an existing file without modifying it | `./vdl --verify-file 'video.mp4'` |

vdl uses the video title when available and adds a suffix like `(2)` to avoid overwriting files. End a new directory path with `/` when using `-o`. **If you specify an exact filename for a single video, vdl may replace that file after verification passes.**

## Batch downloads and retries

Save one HTTP or HTTPS URL per line in a UTF-8 file named `urls.txt`. By default vdl downloads one video per page. Add `--all` to download every video on each page.

```sh
./vdl -a urls.txt --all -o ./videos/
```

If a download fails, vdl continues with the others and prints retry options at the end. For example, to retry only **video 3 on the page listed on line 2**, run the following command.

```sh
./vdl -a urls.txt --lines 2 --candidate 3 -o ./videos/
```

`--lines` counts original file lines, including blanks and `#` comments. `--candidate` selects videos within a page. Both start at 1. If the list or page order changes, check the numbers again with `--info` before retrying.

## Resuming and verifying downloads

- **Interrupted download?** Keep the `.parts` directory and rerun the same command with the same quality and destination. vdl reuses data it can match to the source. Resuming a direct download also requires server support.
- **Transfer at 100%?** Merging or verification may still be in progress. The default `full` check decodes the entire video. Read the final summary for the saved path, verification results, and skipped checks.
- **Verification failed?** vdl preserves the existing file. Use `--verify-file` to check for damage locally. Without the original manifest, this check cannot tell whether any source segments are missing.

### Exit codes

| Code | Meaning |
|---|---|
| `0` | Success (including queries) or cancellation at the preview |
| `1` | Operation failed or local verification incomplete |
| `2` | Invalid arguments, failed verification, or a partial file saved separately |
| `130` | Interrupted by the user |

## FAQ

**How do I change the default folder and concurrency?** Run `./vdl --init-config` to create a configuration file. It preserves any existing file. Edit `~/Library/Application Support/vdl/config.json`, then check the active settings with `./vdl --doctor`.

```json
{
  "download_dir": "~/Movies/vdl",
  "concurrency": 8
}
```

Concurrency defaults to 16 and accepts 1–32 in the configuration file. The `-o` and `-c` options take precedence. Use `VDL_CONFIG` to select a different configuration file or `VDL_DOWNLOAD_DIR` to override the configured directory.

**The video plays in my browser. Why can't vdl find it?** Use the page URL and avoid copying a `blob:` URL. For dynamic pages, try `./vdl 'URL' --engine browser --info` with Chrome and Playwright installed.

**Does the page require sign-in?** Follow the prompts in the browser window. vdl saves the site's session locally. Run `./vdl --browser-logout 'URL'` to remove it.

**How do I check my installation?** Run `./vdl --doctor` to see the version, paths, and dependencies. Use `./vdl --help` for all options. Remove personal paths, private links, and sign-in details before sharing any output.

## Usage limits

Only download content you have permission to save. vdl does not support DRM-protected video. For live streams, only the segments still available in the current playlist can be saved.

[MIT License](LICENSE) · Copyright © 2026 MosCloud
