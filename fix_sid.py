import io
p = r"cordis-plugin\lingshu-startup\context-pressure.js"
s = io.open(p, encoding="utf-8").read()
OLD = """    const _sid = String(session?.id ?? session ?? 'default').replace(/[^a-zA-Z0-9_-]/g, '_').slice(-40)"""
NEW = """    // v6.40.1 修：原来 `.slice(-40)` 从**尾部**截 40 位——会话 id 一旦超过 40 字符，
    // 前面的 "sess" 被砍掉，只剩 "ion-<uuid>"，于是文件名变成
    // `.context-pressure-ion-3953d6f7-….json`（实测记忆库里堆了 8 个这种残片，
    // 每个会话轮次还在新增，把备份永久文件数一路撑大）。
    // 改成：保留可读前缀 + 稳定短哈希（同一 id 恒定映射同一文件名，不产生新碎片）。
    const _rawSid = String(session?.id ?? session ?? 'default').replace(/[^a-zA-Z0-9_-]/g, '_')
    let _sid
    if (_rawSid.length <= 40) {
      _sid = _rawSid
    } else {
      // 简单稳定的 32 位 FNV-1a，够用且不引入依赖
      let _h = 0x811c9dc5
      for (let _i = 0; _i < _rawSid.length; _i++) {
        _h ^= _rawSid.charCodeAt(_i)
        _h = Math.imul(_h, 0x01000193) >>> 0
      }
      _sid = `${_rawSid.slice(0, 16)}_${_h.toString(16)}`
    }"""
assert OLD in s, "未找到原行"
s = s.replace(OLD, NEW, 1)
io.open(p, "w", encoding="utf-8", newline="").write(s)
print("已修复")
