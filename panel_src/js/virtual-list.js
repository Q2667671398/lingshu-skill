/* 虚拟列表（分块懒渲染，保留卡片自然高度）。
 * 为什么不做定高窗口：记忆卡长短不一，强行定高会把内容裁掉。
 * 做法：先渲 80 条，底部放哨兵；滚动接近时再追加 80 条。
 * 对几千条记忆足够消除"一次性 innerHTML 卡死主线程"的问题。
 */
(function () {
  "use strict";
  if (window.LSVirtual) return;
  var CHUNK = 80;

  function render(containerId, rows, htmlFn, opts) {
    var box = document.getElementById(containerId);
    if (!box || !Array.isArray(rows)) return false;
    opts = opts || {};
    var chunk = opts.chunk || CHUNK;
    box.innerHTML = "";
    var i = 0, sentinel = document.createElement("div");
    sentinel.className = "ls-more";
    sentinel.style.cssText = "padding:10px 12px;color:var(--muted);font-size:12px;text-align:center";
    box.appendChild(sentinel);

    var loadingMore = false;

    function more() {
      if (i >= rows.length) {
        // 本地数组已渲染完：若还有服务端更多数据，触发 onExhausted 续拉一页
        if (typeof opts.onExhausted === "function") {
          if (loadingMore) return;
          loadingMore = true;
          sentinel.textContent = "加载中…";
          Promise.resolve(opts.onExhausted()).then(function (added) {
            loadingMore = false;
            if (added) {
              // rows 是同一个数组（调用方 push 追加），继续渲染新追加的那批
              more();
              // 若哨兵仍在视口内（新卡片不够高），再补一轮，避免停在"加载中…"
              var guard = 0;
              (function pump() {
                if (guard++ > 8) return;
                if (i >= rows.length) return;   // 已渲染完（或又在等下一轮）
                var r = sentinel.getBoundingClientRect();
                var vh = window.innerHeight || document.documentElement.clientHeight || 800;
                if (r.top < vh + 600) { more(); requestAnimationFrame(pump); }
              })();
            } else {
              sentinel.textContent = i >= rows.length ? "" : "继续滚动加载…（" + i + "/" + rows.length + "）";
            }
          }).catch(function () { loadingMore = false; sentinel.textContent = ""; });
        } else {
          sentinel.textContent = "";
        }
        return;
      }
      var frag = document.createDocumentFragment();
      var end = Math.min(i + chunk, rows.length);
      for (; i < end; i++) {
        var tpl = document.createElement("template");
        tpl.innerHTML = htmlFn(rows[i]);
        frag.appendChild(tpl.content);
      }
      box.insertBefore(frag, sentinel);
      sentinel.textContent = i < rows.length ? "继续滚动加载…（" + i + "/" + rows.length + "）" : "";
    }

    if (!box._lsObserver) {
      box._lsObserver = new IntersectionObserver(function (es) {
        if (es[0] && es[0].isIntersecting) more();
      }, { rootMargin: "600px" });
    }
    box._lsObserver.disconnect();
    box._lsObserver.observe(sentinel);
    more();
    return true;
  }

  window.LSVirtual = { render: render, chunk: CHUNK };
})();
