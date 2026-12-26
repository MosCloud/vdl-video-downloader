"""媒体容器的本地完整性检查。"""


def truncated_mdat(path: str, size: int) -> bool:
    """仅当 MP4/MOV 顶层 mdat 明确声明的末端越过文件尾时返回 True。"""
    offset = 0
    try:
        with open(path, "rb", buffering=0) as stream:
            while offset + 8 <= size:
                stream.seek(offset)
                header = stream.read(8)
                if len(header) != 8:
                    return False
                length = int.from_bytes(header[:4], "big")
                if length == 0:  # 延伸到文件尾，没有独立的长度证据。
                    return False
                if length == 1:
                    extended = stream.read(8)
                    if len(extended) != 8 or offset + 16 > size:
                        return False
                    length = int.from_bytes(extended, "big")
                    if length < 16:
                        return False
                elif length < 8:
                    return False
                offset += length
                if offset > size:
                    return header[4:] == b"mdat"
    except OSError:
        return False
    return False
