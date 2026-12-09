import { expect, test } from "@playwright/test";

test("HappyWan restored trend does not launch on open and retries the same confirmed intent", async ({ page }) => {
  const sent: Record<string, unknown>[] = [];
  let quotes = 0;
  let opens = 0;
  await page.route("https://telegram.org/js/telegram-web-app.js", route => route.fulfill({
    contentType: "application/javascript", body: "",
  }));
  await page.route("**/api/web/me", route => route.fulfill({ json: { data: { id: 8, credits: 100 } } }));
  await page.route("**/api/web/models/video", route => route.fulfill({ json: { data: [{ key: "happywan" }] } }));
  await page.route("**/api/web/trends/19/happywan/prepare?*", route => {
    opens += 1;
    expect(new URL(route.request().url()).searchParams.get("from_generation")).toBe("15");
    return route.fulfill({ json: {
      owner_id: 8, revision: 3, requires_confirmation: true, trend: { title: "Тренд движения" },
      recipe: { duration: 5, resolution: "720p", aspect_ratio: "9:16",
        slots: [{ id: "own", kind: "image", title: "Своё фото", replaceable: true, required: true },
          { id: "fixed", kind: "video", title: "Движение", replaceable: false, required: true }] },
      reader_assets: { own: "only-current-account-fixture" },
    } });
  });
  await page.route("**/api/web/trends/19/happywan/quote", route => {
    quotes += 1;
    return route.fulfill({ json: {
      cost_credits: 28, billable_seconds: 7, reference_seconds: 2, can_run: true, confirmation: "signed-confirmation-fixture",
    } });
  });
  await page.route("**/api/web/trends/19/happywan/run", route => {
    sent.push(route.request().postDataJSON());
    if (sent.length === 1) return route.abort("connectionreset");
    return route.fulfill({ status: 202, json: { task: { id: 31, status: "pending" }, replayed: true } });
  });
  await page.route("**/api/web/generations/31", route => route.fulfill({ json: { data: { id: 31, status: "pending" } } }));
  await page.goto("/app/?service=happywan&trend=19&from_generation=15");
  const dialog = page.getByRole("dialog", { name: "Тренд движения" });
  await expect(dialog).toContainText("Движение · сохранён в тренде");
  await expect(dialog).toContainText("Материал добавлен");
  await expect(dialog.getByLabel("Загрузить: Движение")).toHaveCount(0);
  expect(opens).toBe(1);
  expect(quotes).toBe(0);
  expect(sent).toHaveLength(0);
  await dialog.getByRole("button", { name: "Проверить цену" }).click();
  await expect(dialog.getByRole("region", { name: "Подтверждение стоимости" })).toContainText("28 кр.");
  expect(sent).toHaveLength(0);
  await dialog.getByRole("button", { name: "Подтвердить запуск" }).click();
  await expect(dialog.getByRole("button", { name: "Повторить отправку без второго списания" })).toBeVisible();
  await dialog.getByRole("button", { name: "Повторить отправку без второго списания" }).click();
  await expect(page.getByRole("region", { name: "Результат HappyWan" })).toContainText("Задача №31");
  expect(sent).toHaveLength(2);
  expect(sent[0]).toEqual(sent[1]);
  expect(sent[0]).toEqual({ owner_id: 8, revision: 3, reader_assets: { own: "only-current-account-fixture" }, confirmation: "signed-confirmation-fixture" });
});
