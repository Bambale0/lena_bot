import { startOpening } from "./startup/opening-gate";

const root = document.getElementById("root");
if (!root) throw new Error("Mini App root element is missing");

const search = new URLSearchParams(location.search);
const standaloneHappyWan = search.get("service")?.trim().toLowerCase() === "happywan"
  && !search.has("tgWebAppData")
  && !new URLSearchParams(location.hash.slice(1)).has("tgWebAppData")
  && !window.Telegram?.WebApp?.initData;

// Independent legacy and public HappyWan entry points retain their existing flow.
const gate = search.get("legacy") === "1" || standaloneHappyWan ? null : startOpening(root);
void import("./bootstrap").then(({ mountApplication }) => {
  mountApplication(root, gate?.settle);
}).catch(error => {
  console.error("[apix:startup] application chunk failed", error);
  if (gate) gate.fail();
  else {
    const retry = document.createElement("button");
    retry.textContent = "Не удалось загрузить приложение. Повторить";
    retry.onclick = () => location.reload();
    root.replaceChildren(retry);
  }
});
