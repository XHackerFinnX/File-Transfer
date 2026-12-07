"""Manual disaster restore UI on desktop/mobile, against the isolated fixture only."""

import argparse
import asyncio
import json

from playwright.async_api import async_playwright


async def check_manual_order(page, origin):
    api = origin + "/tilda/shelwear/form/submissions?secret=test-only"

    async def manual_order():
        response = await page.request.get(api)
        return next(row for row in (await response.json())["submissions"]
                    if row["payload"]["payment"]["orderid"] == "manual-001")

    await page.get_by_role("button", name="Добавить запись", exact=True).click()
    dialog = page.get_by_role("dialog")
    await dialog.get_by_label("Номер заказа", exact=True).fill("manual-001")
    await dialog.get_by_label("Название товара").fill("Свитшот")
    await dialog.get_by_label("SKU").fill("shirt-XL")
    await dialog.get_by_label("Цвет").fill("Синий")
    await dialog.get_by_label("Размер").fill("XL")
    await dialog.get_by_label("Количество").fill("2")
    await dialog.get_by_label("Цена", exact=True).fill("125.35")
    await dialog.get_by_role("button", name="Добавить товар").click()
    second = dialog.locator(".order-record-product").nth(1)
    await second.get_by_label("Название товара").fill("Носки")
    await second.get_by_label("Цена", exact=True).fill("19.99")
    await dialog.get_by_label("Имя", exact=True).fill("Новый покупатель")
    await dialog.get_by_label("Телефон").fill("+79001112233")
    await dialog.get_by_label("Почта").fill("buyer@example.test")
    await dialog.get_by_label("Есть доставка").check()
    await dialog.get_by_label("Название", exact=True).fill("Курьер")
    await dialog.get_by_label("Стоимость доставки").fill("30.11")
    await dialog.get_by_label("ФИО получателя").fill("Получатель")
    await dialog.get_by_label("Адрес доставки").fill("Тестовый адрес")
    await dialog.get_by_label("Комментарий к доставке").fill("Позвонить")
    await dialog.get_by_label("Трек-номер").fill("TRACK01")
    await dialog.get_by_label("ID доставки").fill("delivery-01")
    assert "300,80" in await dialog.locator("[data-order-total]").inner_text()
    await dialog.get_by_role("button", name="Добавить запись", exact=True).click()
    await dialog.wait_for(state="detached")
    saved = await manual_order()
    assert saved["customer_name"] == "Новый покупатель"
    assert saved["customer_email"] == "buyer@example.test"
    assert saved["contact"] == "+79001112233"
    assert saved["payload_type"] == "json"
    payment = saved["payload"]["payment"]
    assert payment["subtotal"] == "270.69" and payment["amount"] == "300.8"
    assert payment["delivery_price"] == 30.11 and payment["delivery_track_number"] == "TRACK01"
    assert payment["delivery_id"] == "delivery-01"
    assert payment["products"][0] == {
        "sku": "shirt-XL", "name": "Свитшот", "price": "125.35", "amount": 250.7, "quantity": 2,
        "options": [{"option": "Цвет", "variant": "Синий"}, {"option": "Размер", "variant": "XL"}],
    }
    card = page.locator(".submission-card").filter(has_text="Новый покупатель")
    await card.locator("summary.submission-header").click()
    await card.get_by_role("button", name="Редактировать", exact=True).click()
    assert await dialog.get_by_label("Трек-номер").input_value() == "TRACK01"
    await dialog.get_by_label("Есть доставка").uncheck()
    await dialog.get_by_label("Имя", exact=True).fill("Покупатель после правки")
    await dialog.get_by_label("Номер ИМ").fill("shop-001")
    await second.get_by_role("button", name="Удалить товар").click()
    await dialog.get_by_role("button", name="Сохранить").click()
    await dialog.wait_for(state="detached")
    edited = await manual_order()
    assert edited["id"] == saved["id"] and edited["created_at"] == saved["created_at"]
    assert edited["customer_name"] == "Покупатель после правки" and edited["im_number"] == "shop-001"
    payment = edited["payload"]["payment"]
    assert payment["amount"] == "250.7" and len(payment["products"]) == 1
    assert "delivery" not in payment and "delivery_track_number" not in payment


async def check_cdek_registration(page, origin):
    api = origin + "/tilda/shelwear/form/submissions?secret=test-only"
    await page.request.post(origin + "/__test__/cdek/missing")
    add = page.get_by_role("button", name="Добавить запись", exact=True)
    assert await add.evaluate("(button) => getComputedStyle(button).backgroundColor") == "rgb(147, 197, 253)"
    await add.click()
    dialog = page.get_by_role("dialog")
    assert await page.evaluate("""() => {
        const filters = document.querySelector(".filters-card").getBoundingClientRect();
        const y = Math.max(0, Math.min(innerHeight - 1, filters.top + 10));
        return !!document.elementFromPoint(innerWidth / 2, y).closest(".email-modal-backdrop");
    }""")
    await dialog.get_by_label("Номер заказа", exact=True).fill("browser-cdek")
    await dialog.get_by_label("Название товара").fill("Товар СДЭК")
    await dialog.get_by_label("Цена", exact=True).fill("125")
    await dialog.get_by_label("Имя", exact=True).fill("Покупатель СДЭК")
    await dialog.get_by_label("Телефон").fill("+79001112233")
    await dialog.get_by_label("Почта").fill("buyer@example.test")
    checkbox = dialog.get_by_role("checkbox", name="Создать заказ в СДЭК")
    assert not await checkbox.is_checked()
    await checkbox.check()
    assert await dialog.get_by_label("Есть доставка").is_checked()
    await dialog.get_by_label("Название", exact=True).fill("Доставка в ПВЗ СДЭК")
    await dialog.get_by_label("Код ПВЗ СДЭК").fill("NSK9")
    await dialog.get_by_role("button", name="Добавить запись", exact=True).click()
    await dialog.wait_for(state="detached")
    card = page.locator(".submission-card").filter(has_text="Покупатель СДЭК")
    assert "shop_browser-cdek" in await card.locator(".submission-header .im-custom").inner_text()
    await card.locator("summary.submission-header").click()
    assert await card.get_by_text("1234567890", exact=True).is_visible()
    await card.get_by_role("button", name="Редактировать", exact=True).click()
    assert await checkbox.count() == 0
    await page.keyboard.press("Escape")

    for changed in (False, True):
        order_id = f"edit-cdek-{int(changed)}"
        name = f"Заказ на редактирование {int(changed)}"
        order = {
            "payload": {
                "Name": name, "Phone": "+79001112233", "Email": "buyer@example.test",
                "payment": {"orderid": order_id, "delivery": "ПВЗ", "delivery_pickup_id": "NSK9",
                            "products": [{"name": "Футболка", "quantity": 1, "price": "27"}]},
            },
        }
        if changed:
            order["im_number"] = "custom-edit"
        assert (await page.request.post(api, data=order)).ok
        await page.reload()
        card = page.locator(".submission-card").filter(has_text=name)
        await card.locator("summary.submission-header").click()
        await card.get_by_role("button", name="Редактировать", exact=True).click()
        create = dialog.get_by_role("button", name="Сохранить и создать в СДЭК")
        if changed:
            assert not await create.is_visible()
            await checkbox.check()
            await dialog.get_by_role("button", name="Сохранить", exact=True).click()
        else:
            assert not await checkbox.is_visible()
            await create.click()
        await dialog.wait_for(state="detached")
        assert ("custom-edit" if changed else "shop_" + order_id) in await card.locator(".submission-header .im-custom").inner_text()
        await card.locator("summary.submission-header").click()
        assert await card.get_by_text("1234567890", exact=True).is_visible()
    effects = await (await page.request.get(origin + "/__test__/effects")).json()
    assert effects["cdek_creates"] == effects["smtp_calls"] == 3

    await page.request.post(origin + "/__test__/cdek/invalid")
    order["payload"]["Name"] = "Заказ с ошибкой СДЭК"
    order["payload"]["payment"]["orderid"] = "error-cdek"
    order.pop("im_number", None)
    assert (await page.request.post(api, data={**order, "create_cdek": True})).ok
    await page.reload()
    card = page.locator(".submission-card").filter(has_text="Заказ с ошибкой СДЭК")
    header = card.locator("summary.submission-header")
    assert "Ошибка регистрации" not in await header.inner_text()
    assert "Номер ИМ error-cdek" in await header.inner_text()
    assert await header.locator(".im-custom").count() == 0
    await header.click()
    assert await card.get_by_text("Ошибка регистрации в СДЭК", exact=False).is_visible()


async def check(origin, chromium):
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=chromium, headless=True, args=["--no-sandbox"])
        try:
            for width, height in ((1440, 1000), (390, 844)):
                context = await browser.new_context(viewport={"width": width, "height": height})
                assert (await context.request.post(origin + "/__test__/reset")).ok
                await context.request.post(origin + "/__test__/google/enable")
                await context.request.post(origin + "/__test__/database/down")
                payload = {"Name": "Тестовый клиент", "Email": "buyer@example.test", "payment": {
                    "orderid": "backup-order", "amount": "3500", "delivery": "Самовывоз",
                    "products": [{"name": "Футболка", "sku": "shirt-L", "quantity": 1, "price": "3500"}]}}
                response = await context.request.post(origin + "/tilda/shelwear/webhook", data=payload)
                assert response.ok and (await response.json())["external_backup"]["status"] == "saved"
                effects = await (await context.request.get(origin + "/__test__/effects")).json()
                copy, = effects["copies"]
                assert effects["smtp_calls"] == 0
                page = await context.new_page()
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                await page.goto(origin + "/tilda/shelwear/form?secret=test-only")
                await page.get_by_text("Копия в Google Таблице", exact=True).wait_for()
                assert await page.get_by_role("link", name="Резервная таблица").count() == 0
                # Simulate losing the local/PG test storage, while retaining the external copy.
                await context.request.post(origin + "/__test__/reset")
                await page.reload()
                await page.get_by_role("button", name="Добавить запись", exact=True).click()
                await page.get_by_role("button", name="Импорт из JSON").click()
                await page.locator("[data-record-import]").fill(json.dumps(copy, ensure_ascii=False))
                await page.locator("[data-record-fill]").click()
                assert await page.locator('[data-record-field="id"]').input_value() == copy["submission"]["id"]
                assert json.loads(await page.locator('[data-record-field="payload"]').input_value()) == payload
                assert await page.locator('[data-record-field="site"]').input_value() == "shelwear"
                await page.locator("[data-record-save]").click()
                await page.locator("[data-record-form]").wait_for(state="detached")
                await page.locator(".submission-card").wait_for()
                effects = await (await context.request.get(origin + "/__test__/effects")).json()
                assert effects["smtp_calls"] == 0 and effects["cdek_updates"] == 0
                await page.get_by_role("button", name="Добавить запись", exact=True).click()
                await page.get_by_role("button", name="Импорт из JSON").click()
                await page.locator("[data-record-import]").fill("broken JSON")
                await page.locator("[data-record-fill]").click()
                assert "Не удалось заполнить" in await page.locator("[data-record-status]").inner_text()
                await page.keyboard.press("Escape")
                await page.locator("[data-record-form]").wait_for(state="detached")
                await check_manual_order(page, origin)
                await check_cdek_registration(page, origin)
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                assert not errors, errors
                await context.close()
            print("Browser restore, modal layering, manual orders and CDEK registration passed on desktop and mobile")
        finally:
            await browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--origin", default="http://127.0.0.1:8010")
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    arguments = parser.parse_args()
    asyncio.run(check(arguments.origin, arguments.chromium))
