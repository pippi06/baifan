"""控制台页面的拆和拼。只给改代码的人用，插件运行时不会读它。

pages/baifan/index.html 是唯一的正本，脚本里用「//# 名字」一行分段，每段一个功能。
  python tools/console.py split 目录    按段拆成 js/序号-名字.js，另有 style.css 和 page.html
  python tools/console.py build 目录    拼回 index.html，重算 CSP 里的校验值
  python tools/console.py seal          直接改了 index.html 之后，只重算校验值
  python tools/console.py check         核对分段名不重复、校验值对得上
拆了什么都不改再拼回去，和原来一个字节都不差。改完脚本不重算校验值，浏览器会拦下整个页面。
"""
import base64
import hashlib
import re
import sys
from pathlib import Path

PAGE = Path(__file__).resolve().parents[1] / "pages" / "baifan" / "index.html"
MARK = re.compile(r"^//# ([\w-]+)\n", re.M)
SCRIPT, STYLE = re.compile(r"(<script>)(.*?)(</script>)", re.S), re.compile(r"(<style>)(.*?)(</style>)", re.S)
HASH = re.compile(r"'sha256-[^']+'")


def read(path):
    with open(path, encoding="utf-8", newline="") as f:
        return f.read()


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text)


def script_of(page):
    found = SCRIPT.findall(page)
    if len(found) != 1:
        raise SystemExit("页面里应当只有一段脚本。")
    return found[0][1]


def digest(script):
    script = script.replace("\r\n", "\n")  # 浏览器读进来会先换成 \n 再核对，照磁盘上的算就对不上
    return "'sha256-" + base64.b64encode(hashlib.sha256(script.encode()).digest()).decode() + "'"


def seal(page):
    page, n = HASH.subn(lambda _: digest(script_of(page)), page, count=1)
    if n != 1:
        raise SystemExit("没找到 CSP 里的校验值。")
    return page


def parts(script):
    """[(名字, 内容)]。第一个标记之前的归「head」，标记那一行算在自己那段里。"""
    spots = [(m[1], m.start()) for m in MARK.finditer(script)]
    names = [name for name, _ in spots]
    if len(set(names)) != len(names) or "head" in names:
        raise SystemExit("分段名重复：" + "、".join(sorted({n for n in names if names.count(n) > 1})))
    ends = [at for _, at in spots[1:]] + [len(script)]
    return [("head", script[:spots[0][1] if spots else len(script)])] + [
        (name, script[at:end]) for (name, at), end in zip(spots, ends)]


def split(folder):
    page = read(PAGE)
    if folder.exists() and any(folder.iterdir()):
        raise SystemExit("目录里已经有东西，换一个空目录。")
    for i, (name, text) in enumerate(parts(script_of(page))):
        write(folder / "js" / f"{i:02d}-{name}.js", text)
    write(folder / "style.css", STYLE.search(page)[2])
    page = SCRIPT.sub(lambda m: m[1] + m[3], page, count=1)
    write(folder / "page.html", STYLE.sub(lambda m: m[1] + m[3], page, count=1))
    print("拆好了，共", len(list((folder / "js").iterdir())), "段。")


def build(folder):
    page = read(folder / "page.html")
    files = sorted((folder / "js").glob("*.js"))
    if not files:
        raise SystemExit("js 目录里没有东西，没有动 index.html。")
    script = "".join(map(read, files))
    parts(script)
    page = STYLE.sub(lambda m: m[1] + read(folder / "style.css") + m[3], page, count=1)
    write(PAGE, seal(SCRIPT.sub(lambda m: m[1] + script + m[3], page, count=1)))
    print("拼好了，校验值已更新。")


def check():
    page = read(PAGE)
    names = [name for name, _ in parts(script_of(page))]
    if HASH.search(page)[0] != digest(script_of(page)):
        raise SystemExit("校验值对不上，先跑一次 seal。")
    print("没问题，", len(names), "段。")


if __name__ == "__main__":
    what, rest = (sys.argv[1:2] or [""])[0], sys.argv[2:]
    if what in ("split", "build") and len(rest) == 1:
        (split if what == "split" else build)(Path(rest[0]))
    elif what == "seal" and not rest:
        write(PAGE, seal(read(PAGE)))
        print("校验值已更新。")
    elif what == "check" and not rest:
        check()
    else:
        raise SystemExit(__doc__)
