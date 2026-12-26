# vdl · 视频下载与校验

**简体中文** · [English](README.en.md)

**一条命令，安心下载。** 在终端粘贴播放页链接，vdl 会自动识别视频，下载后在本地校验文件。也支持 HLS（`.m3u8`）、DASH（`.mpd`）和视频直链。

```sh
vdl 'URL'
```

把 `URL` 换成实际链接，保留引号。核对视频、画质和保存位置，按 **回车** 下载，按 `q` 取消。默认保存到 `~/Downloads`。

[安装](#安装) · [常用命令](#常用命令) · [批量下载与重试](#批量下载与重试) · [断点续传与校验](#断点续传与校验) · [常见问题](#常见问题)

## 安装

完整安装需要 **Python 3.11+**。以 macOS 为例，下载或克隆仓库后，在项目目录运行以下命令。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -c 'import static_ffmpeg; static_ffmpeg.add_paths()'
./vdl --doctor
```

安装过程会下载 FFmpeg 和 ffprobe，用于合并和校验。自检通过后，在项目目录运行 `./vdl 'URL'` 即可，无需配置。

<details>
<summary>在任意目录使用 <code>vdl</code></summary>

在项目目录运行以下命令，为启动器创建符号链接。请保留原目录中的 `vdl`、`vdl.py`、`vdl_core/` 和 `.venv/`。

```sh
mkdir -p "$HOME/.local/bin"
ln -s "$PWD/vdl" "$HOME/.local/bin/vdl"
export PATH="$HOME/.local/bin:$PATH"
vdl --doctor
```

如果新终端找不到 `vdl`，把上面的 `export` 行加入 shell 配置文件（例如 `~/.zshrc`）。

</details>

<a name="3-常用命令"></a>

## 常用命令

只有在交互终端里输入单个链接且不带选项时，vdl 才会显示下载预览。按提示用 `1` 选画质、`3` 改保存位置。同页有多个视频时，回车只下载当前项，`v` 可多选，`a` 全选。

**带下载选项、多个链接、管道或重定向时会跳过预览。** 以下命令在项目目录运行。

| 想做什么 | 命令 |
|---|---|
| 只查看视频编号和可用画质 | `./vdl 'URL' --info` |
| 跳过预览，按默认设置下载 | `./vdl 'URL' --yes` |
| 选择不超过 720p 的最高画质，保存到指定目录 | `./vdl 'URL' -q 720 -o ./videos/` |
| 下载第 1、3、4、5 个视频 | `./vdl 'URL' --candidate 1,3-5` |
| 下载页面中的全部视频 | `./vdl 'URL' --all` |
| 复验已有文件，保留原件 | `./vdl --verify-file 'video.mp4'` |

vdl 优先用视频标题命名，重名时自动加上 `(2)` 等编号。用 `-o` 指定新目录时请保留末尾的 `/`。**如果直接指定文件名，单个视频校验通过后可能替换同名文件。**

## 批量下载与重试

将链接存入 UTF-8 文件 `urls.txt`，每行一个 HTTP 或 HTTPS 地址。默认每页下载一个视频，加 `--all` 下载每页全部视频。

```sh
./vdl -a urls.txt --all -o ./videos/
```

某项下载失败时，vdl 会继续处理其他项，最后给出重试参数。例如，清单**第 2 行**对应的页面只有**第 3 个视频**失败，可以只重试这一项。

```sh
./vdl -a urls.txt --lines 2 --candidate 3 -o ./videos/
```

`--lines` 按文件原行号计数，空行和 `#` 注释也占一行。`--candidate` 按页内视频编号计数。两者都从 1 开始。清单或页面顺序变动后，先用 `--info` 重新核对。

## 断点续传与校验

- **下载中断**后，保留 `.parts` 目录，使用相同的画质和保存位置重跑原命令。vdl 会尝试复用已下载的数据。直链续传还需要服务器支持。
- **传输达到 100%** 后可能仍在合并或校验。默认的 `full` 校验会完整解码视频。请以最后的保存路径、校验结果和跳过项为准。
- **校验失败**时，vdl 会保留已有文件。`--verify-file` 可只读检查本地文件，但无法与源清单对照来确认是否缺段。

### 退出码

| 退出码 | 含义 |
|---|---|
| `0` | 操作成功（含查询）或在预览时取消 |
| `1` | 操作失败或本地复验未完成 |
| `2` | 参数错误、校验失败或另存了缺段文件 |
| `130` | 用户中断 |

## 常见问题

**怎样更改默认目录和并发数？** 运行 `./vdl --init-config` 创建配置，已有文件会保留。编辑 `~/Library/Application Support/vdl/config.json`，再用 `./vdl --doctor` 核对。

```json
{
  "download_dir": "~/Movies/vdl",
  "concurrency": 8
}
```

并发数默认 16，配置范围 1–32。`-o` 和 `-c` 优先于配置文件。也可用 `VDL_CONFIG` 指定配置文件，或用 `VDL_DOWNLOAD_DIR` 覆盖配置中的目录。

**浏览器能播放，vdl 找不到视频？** 请复制播放页链接，避开 `blob:` 地址。动态页面可用 `./vdl 'URL' --engine browser --info` 查看，需要本机 Chrome 和 Playwright。

**页面需要登录？** 按提示在浏览器窗口登录。vdl 会在本机保存该站的会话，可用 `./vdl --browser-logout 'URL'` 删除。

**怎样排查安装问题？** 用 `./vdl --doctor` 查看版本、路径和依赖，用 `./vdl --help` 查看全部选项。分享输出前请隐去个人路径、私密链接和登录信息。

<a name="8-边界与合规"></a>

## 使用边界

仅下载你有权保存的内容。vdl 不支持 DRM 保护的视频。直播只能保存当前清单中仍可访问的片段。

[MIT 许可证](LICENSE) · 版权所有 © 2026 MosCloud
