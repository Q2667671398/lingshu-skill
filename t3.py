import io, sys
sys.path.insert(0, "scripts")
import lesson_extract as le
for c in ["Python 3.13 移除 ZipFile._file，每备份刷一条 warn，改用公开 pwd 属性",
          "手机上输 127.0.0.1 指的是手机自己，永远连不上电脑"]:
    r = le.enrich(c)
    print("sym=", r["symptoms"], "| cat=", r["category"])
