// 用肥鱼自己的分词器（Intl.Segmenter）给一批文本算 keywords，输出 JSON 数组。
// 因为 keywords 必须和肥鱼 BM25 检索侧一致，自己用 Python 分词会对不上。
// 用法：node fish_soul_tokenize.mjs <输入json> <输出json>
//   输入：[{"id":..., "content":...}, ...]
//   输出：[{"id":..., "keywords":"..."}, ...]
import { readFileSync, writeFileSync } from "node:fs";
import { tokenizeForBm25 } from "file:///C:/Users/Administrator/.brain-memory/extensions/installed/dsh-fish-soul/lib/segment.js";

const [, , inp, outp] = process.argv;
const rows = JSON.parse(readFileSync(inp, "utf8"));
const out = rows.map((r) => ({ id: r.id, keywords: tokenizeForBm25(r.content) }));
writeFileSync(outp, JSON.stringify(out), "utf8");
console.log("tokenized", out.length);
