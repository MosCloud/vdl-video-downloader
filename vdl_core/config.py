from collections.abc import Callable
import json
import os
import re

DEFAULT_DOWNLOAD_DIR = os.environ.get("VDL_DOWNLOAD_DIR") or os.path.join(
    os.path.expanduser("~"), "Downloads"
)
DEFAULT_CONCURRENCY = 16
DEFAULT_QUALITY = "best"
DEFAULT_VERIFY = "full"
VERIFY_LEVELS = ("quick", "full", "deep")
CONFIG_PATH = "~/Library/Application Support/vdl/config.json"


def config_path() -> str:
    return os.path.expanduser(os.environ.get("VDL_CONFIG") or CONFIG_PATH)


def init_config() -> str:
    """独占创建配置模板，不保存本次环境变量的覆盖值。"""
    path = config_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    defaults = {"download_dir": "~/Downloads", "concurrency": DEFAULT_CONCURRENCY,
                "quality": DEFAULT_QUALITY, "verify": DEFAULT_VERIFY}
    with open(path, "x", encoding="utf-8") as stream:
        json.dump(defaults, stream, indent=2)
        stream.write("\n")
    return path


def load_config(notify: Callable[[str], None], *, warn_missing: bool = True) -> dict[str, str | int]:
    """只返回可作为 argparse 默认值的下载设置，不创建配置或输出目录。"""
    path = config_path()
    try:
        with open(path, encoding="utf-8-sig") as stream:
            data = json.load(stream)
    except FileNotFoundError:
        if os.path.islink(path):
            notify("配置文件链接的目标不存在，沿用默认设置。")
        elif warn_missing:
            notify("未找到配置文件，沿用默认设置。可用 vdl --init-config 创建。")
        return {}
    except (OSError, ValueError, RecursionError):
        notify("配置文件无法读取或 JSON 无效，沿用默认设置。")
        return {}
    if not isinstance(data, dict):
        notify("配置文件应为 JSON 对象，沿用默认设置。")
        return {}

    options: dict[str, str | int] = {}
    if "download_dir" in data and not os.environ.get("VDL_DOWNLOAD_DIR"):
        value = data["download_dir"]
        directory = value if isinstance(value, str) else ""
        if directory.startswith("~/"):
            directory = os.path.expanduser(directory)
        if (os.path.isabs(directory) and "\0" not in directory
                and (not os.path.exists(directory) or os.path.isdir(directory))):
            # 即使目录尚未创建或带扩展名，也不能被当作固定的输出文件。
            options["output"] = os.path.join(directory, "")
        else:
            notify("配置项 download_dir 需要绝对目录或 ~/ 开头的路径，已忽略。")
    if "concurrency" in data:
        value = data["concurrency"]
        if type(value) is int and 1 <= value <= 32:
            options["concurrency"] = value
        else:
            notify("配置项 concurrency 需要 1–32 的整数，已忽略。")
    if "quality" in data:
        value = data["quality"]
        quality = str(value).strip().lower() if type(value) in (int, str) else ""
        if quality in ("best", "worst") or re.fullmatch(r"[1-9][0-9]*p?", quality):
            options["quality"] = quality
        else:
            notify("配置项 quality 需要 best、worst 或正整数高度（如 720p），已忽略。")
    if "verify" in data:
        if data["verify"] in VERIFY_LEVELS:
            options["verify"] = data["verify"]
        else:
            notify("配置项 verify 需要 quick、full 或 deep，已忽略。")
    if data.keys() - {"download_dir", "concurrency", "quality", "verify"}:
        notify("已忽略未知配置项，仅支持 download_dir、concurrency、quality 和 verify。")
    return options
