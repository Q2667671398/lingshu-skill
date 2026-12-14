import io, sys
sys.path.insert(0, "scripts")
import lesson_extract as le
for c in ["手机上输 127.0.0.1 指的是手机自己，永远连不上电脑",
          "手机连不上面板：ERR_CONNECTION_TIMED_OUT"]:
    print("cat=", le.enrich(c)["category"])
