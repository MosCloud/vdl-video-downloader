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

The preview appears only for a single URL with no options in an interactive terminal. **Prompts and help are in Chinese.** Press `1` to choose a quality when multiple options are available. Press `3` to change the destination. For multiple videos, the numbered list shows titles and episode numbers when available. Press **Enter** (`回车`) for the current video, `v` to select several, or `a` to select all.

**Your quality choice sets the height limit for other videos on this page.** If you select 720p and then choose all, each remaining video uses the highest available quality up to 720p. If no option fits, vdl stops that item.

**Download options, multiple URLs, pipes, and redirection skip the preview.** Run these examples from the project directory.

| Task | Command |
|---|---|
| List videos and quality options for the current item | `./vdl 'URL' --info` |
| Skip the preview and use the defaults | `./vdl 'URL' --yes` |
| Choose a quality up to 720p and save to a folder | `./vdl 'URL' -q 720 -o ./videos/` |
| Download videos 1 and 3 through 5 on the page | `./vdl 'URL' --candidate 1,3-5` |
| Download all videos on the page | `./vdl 'URL' --all` |
| Verify or sign in for this download in a separate Chrome window | `./vdl 'URL' --browser-manual` |
| Check an existing file without modifying it | `./vdl --verify-file 'video.mp4'` |

**Videos keep their original numbers on the page.** For example, selecting only the third video gives you `03 - Lighting.mp4`. If its title is unavailable, vdl uses the page title, as in `Photography - 03.mp4`. Automatic naming adds `(2)` and similar suffixes to avoid overwrites. Resumed downloads keep the original path when possible.

End new directory paths with `/` when using `-o`. **If you specify an exact filename for a single video, vdl may replace that file after verification passes.**

## Batch downloads and retries

Save one HTTP or HTTPS URL per line in a UTF-8 file named `urls.txt`. By default vdl downloads one video per page. Add `--all` to download every video on each page.

```sh
./vdl -a urls.txt --all -o ./videos/
```

If one item fails, vdl continues with the rest. The summary counts successful URLs and videos separately and shows which items to retry. If only **video 3 on the page listed on line 2** failed, retry just that video.

```sh
./vdl -a urls.txt --lines 2 --candidate 3 -o ./videos/
```

`--lines` counts original file lines, including blanks and `#` comments. `--candidate` selects videos within a page. Both start at 1. If the list or page order changes, check the numbers again with `--info` before retrying.

## Resuming and verifying downloads

- **Check free space before downloading.** The preview marks estimates with `约`. Downloads can proceed when the size is unknown. Merging may need extra space. vdl warns when space looks tight and stops on a confirmed shortfall. Free up space or choose another folder.
- **When the transfer reaches 100%**, merging or verification may still be in progress. Solid blocks show transfer progress. Narrow terminals prioritize numbers. Set `NO_COLOR=1` to disable colors. When yt-dlp downloads separate tracks, the byte count and speed refer to the current track. Redirected logs record key stages and results on separate lines.
- **After an interruption**, check the message for retained segments or temporary data. Leave the `.parts` folder in place and retry with the same options and destination. vdl reuses only data it can match to the source. Direct downloads need server support to resume.
- **Check the saved path and verification results.** The summary distinguishes complete downloads, samples, and files with missing segments. Look for warnings or checks that could not run. Failed verification leaves existing files intact.
- **To check a local file**, use `--verify-file`. It leaves the file unchanged and defaults to `full` regardless of download preferences. Without the original manifest, it cannot tell whether source segments are missing.

### Exit codes

| Code | Meaning |
|---|---|
| `0` | Success (including queries) or cancellation at the preview |
| `1` | Operation failed or local verification incomplete |
| `2` | Invalid arguments, failed verification, or a partial file saved separately |
| `130` | Interrupted by the user |

## FAQ

**How do I set download preferences?** Run `./vdl --init-config` to create a configuration file. It preserves any existing file. Edit `~/Library/Application Support/vdl/config.json`, then run `./vdl --doctor` to check the active values and their sources.

```json
{
  "download_dir": "~/Movies/vdl",
  "concurrency": 8,
  "quality": "720p",
  "verify": "full"
}
```

- `concurrency` defaults to 16 and accepts 1–32. `quality` defaults to `best`. Use `worst` or a height limit such as `720` or `"720p"` instead.
- `verify` defaults to `full`, which decodes the entire video. `quick` skips full decoding. `deep` also checks frames near the start and end. Use `--no-verify` to skip verification for one download.
- `-o`, `-c`, `-q`, and `--verify` override the configuration. `VDL_CONFIG` selects a different config file. For the destination, vdl checks `-o`, `VDL_DOWNLOAD_DIR`, and the configured `download_dir` in that order, then falls back to `~/Downloads`.

**The video plays in my browser. Why can't vdl find it?** Use the page URL and avoid copying a `blob:` URL. For dynamic pages, try `./vdl 'URL' --engine browser --info` with Chrome and Playwright installed.

**Stuck on a Cloudflare check or sign-in page?** When you run `vdl 'URL'` in an interactive terminal, vdl can open a separate Chrome window if the page needs your input. Complete the check **within five minutes**. If the site still asks you to sign in, do so in the same window and leave it open. vdl continues on that page.

- **For this task only**, run `./vdl 'URL' --browser-manual` to open the window and download after verification. Add `--info` to inspect the results without saving a video. This requires a single URL and Google Chrome in the Applications folder on macOS. Your saved session stays unchanged.
- **To reuse a sign-in later**, run `./vdl --browser-login 'URL'` to save the site's session locally. Remove it with `./vdl --browser-logout 'URL'`.

Scripts and `--no-login` suppress automatic browser windows. An explicit `--browser-manual` still opens one.

**How do I check my installation?** Run `./vdl --doctor` to see the version, paths, and dependencies. Use `./vdl --help` for all options. Remove personal paths, private links, and sign-in details before sharing any output.

## Usage limits

Only download content you have permission to save. vdl does not support DRM-protected video. For live streams, only the segments still available in the current playlist can be saved.

[MIT License](LICENSE) · Copyright © 2026 MosCloud
