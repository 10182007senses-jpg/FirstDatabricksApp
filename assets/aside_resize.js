// チャット欄(AppShellAside)の左の境目をドラッグして幅を変える。
// ドラッグ中は CSS 変数を直接動かし、離したら Dash の Store(aside-width)に幅を渡す
// (Store が変わると ui_chat._toggle が AppShell の設定を作り直し、ブラウザにも保存される)。
(function () {
  var MIN = 280, MAX = 900, DEFAULT = 380, dragging = false, width = null;

  function root() { return document.querySelector(".mantine-AppShell-root"); }
  function clamp(w) { return Math.round(Math.min(MAX, Math.max(MIN, w, 0), window.innerWidth * 0.75)); }
  function apply(w) {
    var r = root();
    if (!r) return;
    r.style.setProperty("--app-shell-aside-width", w + "px");
    r.style.setProperty("--app-shell-aside-offset", w + "px");
  }
  function clear() {
    var r = root();
    if (!r) return;
    r.style.removeProperty("--app-shell-aside-width");
    r.style.removeProperty("--app-shell-aside-offset");
  }
  function save(w) {
    if (window.dash_clientside && window.dash_clientside.set_props) {
      window.dash_clientside.set_props("aside-width", {data: w});
    }
  }

  document.addEventListener("mousedown", function (e) {
    if (!e.target.closest || !e.target.closest(".aside-resizer")) return;
    dragging = true;
    width = null;
    document.body.classList.add("aside-resizing");
    e.preventDefault();
  });
  document.addEventListener("mousemove", function (e) {
    if (!dragging) return;
    width = clamp(window.innerWidth - e.clientX);
    apply(width);
  });
  document.addEventListener("mouseup", function () {
    if (!dragging) return;
    dragging = false;
    document.body.classList.remove("aside-resizing");
    if (width !== null) save(width);
    // Dash が新しい幅で :root の変数を書き直してから、手で入れた値を外す
    setTimeout(clear, 300);
  });
  document.addEventListener("dblclick", function (e) {
    if (e.target.closest && e.target.closest(".aside-resizer")) save(DEFAULT);
  });
})();
