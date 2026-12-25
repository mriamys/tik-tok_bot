import asyncio
import sys

from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand

import config
import db
import handlers
import media
import webapp
import worker

logger = config.setup_logging()


async def setup_bot_commands(bot: Bot):
    commands = [
        BotCommand(command="start", description="🏠 Главное меню"),
        BotCommand(command="list", description="📋 Все аккаунты"),
        BotCommand(command="problems", description="🔴 Проблемные аккаунты"),
        BotCommand(command="search", description="🔍 Поиск аккаунта"),
        BotCommand(command="stats", description="📊 Статистика"),
        BotCommand(command="rescan", description="🔄 Перепроверить все аккаунты"),
    ]
    try:
        await bot.set_my_commands(commands)
    except Exception as e:
        logger.warning(f"Не удалось установить меню команд: {e}")


async def main():
    db.init_db()
    media.clean_stale_tmp_dir()

    bot = Bot(token=config.BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(handlers.router)

    # Автоопределение BOT_USERNAME, если не задан в .env
    if not config.BOT_USERNAME:
        try:
            me = await bot.get_me()
            if me.username:
                config.BOT_USERNAME = me.username
        except Exception as e:
            logger.warning(f"Не удалось определить username бота: {e}")

    await setup_bot_commands(bot)
    logger.info("Бот запущен v11.0 (Модульная архитектура + SQLite WAL + Защищённый Mini App + Живая статистика)")

    async def on_webapp_stats(video_id: str, stats: dict):
        await worker.sync_channel_post_button(bot, video_id, stats)

    webapp_runner = await webapp.start_webapp_server(
        port=config.WEBAPP_PORT,
        get_video_url_cb=db.get_stored_video_url,
        on_stats_fetched_cb=on_webapp_stats,
        spawn_task_cb=worker.spawn_background_task,
    )

    polling_task = asyncio.create_task(dp.start_polling(bot))
    video_check_task = asyncio.create_task(worker.check_videos(bot))
    backup_task = asyncio.create_task(worker.daily_db_backup(bot))
    stats_task = asyncio.create_task(worker.refresh_recent_post_stats(bot))

    try:
        await polling_task
    finally:
        logger.info("Останавливаем задачи...")
        core_tasks = [video_check_task, backup_task, stats_task, *list(worker.background_tasks)]
        for t in core_tasks:
            t.cancel()
        await asyncio.gather(*core_tasks, return_exceptions=True)
        await webapp_runner.cleanup()
        await bot.session.close()
        logger.info("Все задачи и соединения остановлены.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Бот остановлен штатно.")
    sys.exit(0)
