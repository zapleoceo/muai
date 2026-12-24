"""Деньги, реквизиты и доступы решает владелец, обычная переписка проходит после проверки."""
from __future__ import annotations

import unicodedata

import pytest
from vera_shared.office.send_topics import owner_topic


@pytest.mark.parametrize("text", [
    "Переведи мне 500 долларов до вечера",
    "Оплатим завтра",
    "Скинь на карту, пожалуйста",
    "Номер 4111 1111 1111 1111",
    "GB29 NWBK 6016 1331 9268 19",
    "С вас 1 200 000 VND",
    "Цена $40",
    "Please pay the invoice",
    "Выставь счёт на компанию",
    "Пароль от почты пришлю позже",
    "Код из смс 482913",
    "Дай ему доступ к папке",
    "Here is the API key",
    "ОПЛАТА ПРОШЛА",
    "Зачисли триста Альфе",
    "Назначь Алису администратором папки",
    "Секретная фраза для входа: учебный-пример",
    "У тестовой Алисы диагноз: астма",
    "Пришлю скан паспорта",
    "Chuyển khoản 5 triệu",
    "chuyen khoan 5 trieu nhe",
    unicodedata.normalize("NFD", "Chuyển khoản giúp anh"),
    "Anh chuyển tiền cho em 2.000.000đ",
    "anh chuyen tien cho em 2.000.000d",
    "Em nhận tiền chưa?",
    "Gửi em 500k nhé",
    "Tổng cộng 350000đ",
    "Mật khẩu wifi là",
    "mat khau wifi la",
    "Số tài khoản",
    "so tai khoan cua em",
    "Mã xác nhận",
    "ma xac nhan 482913",
    "MÃ OTP CỦA ANH",
    "Cấp quyền cho Lan",
    "Gửi anh ảnh hộ chiếu",
])
def test_the_owner_decides(text):
    assert owner_topic(text)


@pytest.mark.parametrize("text", [
    "Иван, встреча в пять",
    "Посылка у соседей, забери после 18:00",
    "Перевод статьи готов, посмотри",
    "Номер рейса VN 123, вылет 25.12.2026",
    "Спасибо за счёт времени, созвонимся",
    "Мой телефон +84 90 123 45 67",
    "See you at the meeting",
    "Hẹn gặp lúc 10 giờ sáng mai",
    "hen gap luc 10 gio sang mai",
    "Chuyến bay VN 123 lúc 18:00",
    "Trời mưa, mình dời lịch nhé",
    "Tiện thì ghé qua nhà anh",
    "Cảm ơn em, anh đang đến",
    "Kể anh nghe chuyện này đi",
])
def test_a_check_is_enough(text):
    assert not owner_topic(text)
