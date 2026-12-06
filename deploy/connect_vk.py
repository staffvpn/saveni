"""Check an authorized VK audio token before saving it in the VPS configuration."""

import asyncio
from getpass import getpass
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory

from media import MediaError, download_vk_audio, find_link


def login_for_token():
    """Sign in with the account login and password typed here; neither is stored."""
    try:
        import vkaudiotoken
        from vkaudiotoken import TokenException
    except ImportError:
        raise SystemExit("Сначала установите библиотеку: .venv/bin/pip install vkaudiotoken") from None
    login = input("Логин VK (телефон или почта): ").strip()
    password = getpass("Пароль VK: ")
    errors = []
    for name, receive in (("VK Official", vkaudiotoken.get_vk_official_token),
                          ("Kate Mobile", vkaudiotoken.get_kate_token)):
        code = "GET_CODE"
        for _ in range(2):
            try:
                result = receive(login, password, code)
                print(f"Токен получен через клиент {name}.")
                return result["token"], result["user_agent"]
            except TokenException as error:
                if error.code == TokenException.TWOFA_REQ and code == "GET_CODE":
                    code = input("VK прислал код подтверждения. Введите его: ").strip()
                    continue
                errors.append(f"{name}: {error.extra or error.code}")
                break
            except Exception as error:
                errors.append(f"{name}: {type(error).__name__}")
                break
    raise SystemExit("VK не выдал токен.\n" + "\n".join(errors))


async def main():
    if os.geteuid() != 0 or not sys.stdin.isatty():
        raise SystemExit("Запустите эту команду в терминале VPS под администратором.")
    config = Path("/etc/saveni/bot.env")
    if not config.is_file():
        raise SystemExit("Конфигурация СЕЙВНИ не найдена.")

    url = input("Прямая ссылка VK на трек для проверки: ").strip()
    if not find_link(url) or find_link(url)[1] != "vk_music":
        raise SystemExit("Нужна прямая ссылка VK на аудиозапись.")
    token = getpass("Токен VK Audio (оставьте пустым, чтобы войти по логину и паролю): ").strip()
    if token:
        user_agent = input("User-Agent для этого токена, если нужен: ").strip()
    else:
        token, user_agent = login_for_token()
    if not re.fullmatch(r"[a-zA-Z0-9._~-]+", token):
        raise SystemExit("Проверьте формат токена.")
    if any(char in user_agent for char in '\r\n"\\'):
        raise SystemExit("Проверьте формат User-Agent.")

    try:
        with TemporaryDirectory() as work:
            files = await download_vk_audio(url, Path(work), token, user_agent or None)
            print(f"Полный MP3 проверен ({files[0].stat().st_size} байт).")
    except MediaError as error:
        raise SystemExit(str(error)) from None

    with TemporaryDirectory(dir=config.parent) as work:
        replacement = Path(work) / "bot.env"
        lines = [line for line in config.read_text().splitlines()
                 if not line.startswith(("VK_AUDIO_TOKEN=", "VK_AUDIO_USER_AGENT="))]
        replacement.write_text("\n".join([*lines, f"VK_AUDIO_TOKEN={token}",
                                           f'VK_AUDIO_USER_AGENT="{user_agent}"']) + "\n")
        replacement.chmod(0o600)
        os.replace(replacement, config)
    print("Доступ VK сохранён. Теперь перезапустите службу saveni.")


if __name__ == "__main__":
    asyncio.run(main())
