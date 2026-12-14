import io
s = io.open("scripts/panel_server.py", encoding="utf-8").read()
i = s.find("def _pair_pin(self):")
print(s[i:i+1400] if i>=0 else "not found")
