/* マスターの一覧:行のどこを押しても、左の名前のボタンを押したことにする。
   キーボードと読み上げでは、今までどおり名前のボタンを使う。 */
document.addEventListener("click", function (e) {
  const row = e.target.closest && e.target.closest("tr.row-open");
  if (!row || e.target.closest("button, a, input")) return;
  if (String(window.getSelection())) return; // 文字をなぞって選んだだけのときは開かない
  const open = row.querySelector("button");
  if (open) open.click();
});
