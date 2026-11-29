import json
import os
import time
import asyncpg
import discord
from discord import app_commands
from discord.ext import commands

ROLE_MEMBER_NAME = "Боец"
ROLE_RECRUITER_NAME = "Рекрут"
WELCOME_CHANNEL_NAME = "заявка-в-клан"
MAX_WARNS = 3
NEWBIE_IMMUNITY_SEC = 48 * 3600  # Иммунитет новичков: 2 суток (48 часов)

db_pool = None
stats_data = {}
voice_sessions = {}

async def init_db():
    global db_pool, stats_data
    db_url = os.getenv("DATABASE_URL")
    if not db_url:
        print("ВНИМАНИЕ: DATABASE_URL не задан!")
        return
    db_pool = await asyncpg.create_pool(db_url)
    async with db_pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS clan_users (
                user_id TEXT PRIMARY KEY,
                voice_sec BIGINT DEFAULT 0,
                capts INT DEFAULT 0,
                last_seen DOUBLE PRECISION DEFAULT 0,
                game_nick TEXT DEFAULT '',
                warns TEXT DEFAULT '[]',
                joined_clan_ts DOUBLE PRECISION DEFAULT 0,
                afk_until DOUBLE PRECISION DEFAULT 0,
                afk_reason TEXT DEFAULT ''
            )
        """)
        # Безопасно добавляем новые колонки, если таблица уже существовала
        await conn.execute("ALTER TABLE clan_users ADD COLUMN IF NOT EXISTS joined_clan_ts DOUBLE PRECISION DEFAULT 0")
        await conn.execute("ALTER TABLE clan_users ADD COLUMN IF NOT EXISTS afk_until DOUBLE PRECISION DEFAULT 0")
        await conn.execute("ALTER TABLE clan_users ADD COLUMN IF NOT EXISTS afk_reason TEXT DEFAULT ''")

        rows = await conn.fetch("SELECT * FROM clan_users")
        for r in rows:
            stats_data[r["user_id"]] = {
                "voice_sec": r["voice_sec"],
                "capts": r["capts"],
                "last_seen": r["last_seen"],
                "game_nick": r["game_nick"] or "",
                "warns": json.loads(r["warns"] or "[]"),
                "joined_clan_ts": r["joined_clan_ts"] or 0,
                "afk_until": r["afk_until"] or 0,
                "afk_reason": r["afk_reason"] or ""
            }
    print(f"База данных подключена! Загружено профилей: {len(stats_data)}")

async def sync_user_db(user_id: int):
    if not db_pool:
        return
    uid = str(user_id)
    info = stats_data.get(uid)
    if not info:
        return
    async with db_pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO clan_users (user_id, voice_sec, capts, last_seen, game_nick, warns, joined_clan_ts, afk_until, afk_reason)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
            ON CONFLICT (user_id) DO UPDATE SET
                voice_sec = EXCLUDED.voice_sec,
                capts = EXCLUDED.capts,
                last_seen = EXCLUDED.last_seen,
                game_nick = EXCLUDED.game_nick,
                warns = EXCLUDED.warns,
                joined_clan_ts = EXCLUDED.joined_clan_ts,
                afk_until = EXCLUDED.afk_until,
                afk_reason = EXCLUDED.afk_reason
        """, uid, info["voice_sec"], info["capts"], info["last_seen"], info["game_nick"],
            json.dumps(info["warns"], ensure_ascii=False), info["joined_clan_ts"], info["afk_until"], info["afk_reason"])

def touch_user(user_id: int, nick: str = None, set_joined: bool = False):
    uid = str(user_id)
    if uid not in stats_data:
        stats_data[uid] = {
            "voice_sec": 0, "capts": 0, "last_seen": time.time(),
            "game_nick": "", "warns": [], "joined_clan_ts": 0, "afk_until": 0, "afk_reason": ""
        }
    stats_data[uid]["last_seen"] = time.time()
    if nick:
        stats_data[uid]["game_nick"] = nick
    if set_joined:
        stats_data[uid]["joined_clan_ts"] = time.time()

async def flush_active_voice(guild: discord.Guild):
    now = time.time()
    for uid_str, join_ts in list(voice_sessions.items()):
        member = guild.get_member(int(uid_str))
        if member and member.voice and member.voice.channel and member.voice.channel != guild.afk_channel:
            touch_user(int(uid_str))
            stats_data[uid_str]["voice_sec"] += int(now - join_ts)
            voice_sessions[uid_str] = now
            await sync_user_db(int(uid_str))

def can_review(member: discord.Member) -> bool:
    if member.guild_permissions.administrator:
        return True
    role = discord.utils.get(member.guild.roles, name=ROLE_RECRUITER_NAME)
    return role in member.roles if role else False

class CaptView(discord.ui.View):
    def __init__(self, max_players: int, title: str, target: str, time_str: str):
        super().__init__(timeout=None)
        self.max_players = max_players
        self.title = title
        self.target = target
        self.time_str = time_str
        self.roster = []
        self.counted_users = set()

    def create_embed(self):
        embed = discord.Embed(
            title=f"⚔️ {self.title}",
            description=f"**Бизнес / Район:** {self.target}\n**Время:** {self.time_str}\n**Формат:** {self.max_players}x{self.max_players}",
            color=discord.Color.red()
        )
        lines = [f"{i+1} - {self.roster[i].mention}" if i < len(self.roster) else f"{i+1} - *Пусто*" for i in range(self.max_players)]
        embed.add_field(name=f"Состав ({len(self.roster)}/{self.max_players})", value="\n".join(lines), inline=False)
        return embed

    @discord.ui.button(label="Записаться на капт", style=discord.ButtonStyle.success, emoji="⚔️", custom_id="capt_join")
    async def join_capt(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user in self.roster:
            return await interaction.response.send_message("Ты уже записан на капт!", ephemeral=True)
        if len(self.roster) >= self.max_players:
            return await interaction.response.send_message("Все места заняты!", ephemeral=True)
        self.roster.append(interaction.user)
        touch_user(interaction.user.id)
        if interaction.user.id not in self.counted_users:
            self.counted_users.add(interaction.user.id)
            stats_data[str(interaction.user.id)]["capts"] += 1
        await sync_user_db(interaction.user.id)
        await interaction.response.edit_message(embed=self.create_embed(), view=self)

    @discord.ui.button(label="Выйти с капта", style=discord.ButtonStyle.danger, emoji="❌", custom_id="capt_leave")
    async def leave_capt(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user not in self.roster:
            return await interaction.response.send_message("Тебя и так нет в списке!", ephemeral=True)
        self.roster.remove(interaction.user)
        await interaction.response.edit_message(embed=self.create_embed(), view=self)

    @discord.ui.button(label="Кто не в войсе?", style=discord.ButtonStyle.secondary, emoji="🔍", custom_id="capt_check_voice")
    async def check_voice(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not can_review(interaction.user):
            return await interaction.response.send_message("⛔ Проверять войс могут только офицеры/рекрутеры!", ephemeral=True)
        if not self.roster:
            return await interaction.response.send_message("Список на капт пока пуст.", ephemeral=True)
        missing = []
        for u in self.roster:
            member = interaction.guild.get_member(u.id)
            if not member or not member.voice or not member.voice.channel or member.voice.channel == interaction.guild.afk_channel:
                missing.append(u.mention)
        if not missing:
            return await interaction.response.send_message("✅ **Все записавшиеся уже сидят в голосовых каналах!**", ephemeral=True)
        await interaction.response.send_message(
            content=f"🔊 **Срочно зайти в войс на капт ({self.target}):** {', '.join(missing)}",
            allowed_mentions=discord.AllowedMentions(users=True)
        )
pending_applicants = set()

class ReviewApplicationView(discord.ui.View):
    def __init__(self, applicant: discord.Member, game_nick: str):
        super().__init__(timeout=None)
        self.applicant = applicant
        self.game_nick = game_nick

    @discord.ui.button(label="Принять в клан", style=discord.ButtonStyle.success, emoji="✅")
    async def accept_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not can_review(interaction.user):
            return await interaction.response.send_message(f"⛔ Нужна роль `{ROLE_RECRUITER_NAME}`!", ephemeral=True)
        pending_applicants.discard(self.applicant.id)
        role = discord.utils.get(interaction.guild.roles, name=ROLE_MEMBER_NAME)
        if not role:
            return await interaction.response.send_message(f"Ошибка: роль `{ROLE_MEMBER_NAME}` не найдена!", ephemeral=True)
        try:
            await self.applicant.add_roles(role)
        except discord.Forbidden:
            return await interaction.response.send_message("Ошибка прав: перетащите роль бота ВЫШЕ роли 'Боец'!", ephemeral=True)
        try:
            await self.applicant.edit(nick=self.game_nick)
        except Exception:
            pass
        touch_user(self.applicant.id, nick=self.game_nick, set_joined=True)
        await sync_user_db(self.applicant.id)
        try:
            await self.applicant.send(f"🎉 Ваша заявка на сервере **{interaction.guild.name}** одобрена! Доступ открыт.")
        except Exception:
            pass
        embed = interaction.message.embeds[0]
        embed.color = discord.Color.green()
        embed.add_field(name="Решение", value=f"✅ Принят (проверил {interaction.user.mention})", inline=False)
        await interaction.response.edit_message(embed=embed, view=None)

    @discord.ui.button(label="Отклонить", style=discord.ButtonStyle.danger, emoji="❌")
    async def reject_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not can_review(interaction.user):
            return await interaction.response.send_message(f"⛔ Нужна роль `{ROLE_RECRUITER_NAME}`!", ephemeral=True)
        pending_applicants.discard(self.applicant.id)
        try:
            await self.applicant.send(f"❌ Ваша заявка в клан на сервере **{interaction.guild.name}** отклонена.")
        except Exception:
            pass
        embed = interaction.message.embeds[0]
        embed.color = discord.Color.dark_gray()
        embed.add_field(name="Решение", value=f"❌ Отклонен (проверил {interaction.user.mention})", inline=False)
        await interaction.response.edit_message(embed=embed, view=None)

class ApplicationModal(discord.ui.Modal, title="Анкета на вступление в клан"):
    game_nick = discord.ui.TextInput(label="Ваш игровой ник (Robrun)", placeholder="Например: AceXGods", max_length=32)
    age = discord.ui.TextInput(label="Ваш возраст", placeholder="Например: 18", max_length=10)
    timezone = discord.ui.TextInput(label="Часовой пояс", placeholder="Например: МСК, +2 от МСК", max_length=30)
    online_hours = discord.ui.TextInput(label="Со скольки до скольки играете / онлайн", placeholder="Например: с 15:00 до 22:00 (5-6 ч.)", max_length=100)
    experience = discord.ui.TextInput(label="Стаж, опыт на каптах и стрельба", style=discord.TextStyle.paragraph, placeholder="Опишите ваш опыт...", max_length=500)

    async def on_submit(self, interaction: discord.Interaction):
        review_channel = interaction.guild.get_channel(self.review_channel_id)
        if not review_channel:
            return await interaction.response.send_message("Ошибка: канал заявок не найден.", ephemeral=True)
        pending_applicants.add(interaction.user.id)
        recruiter_role = discord.utils.get(interaction.guild.roles, name=ROLE_RECRUITER_NAME)
        ping_text = f"{recruiter_role.mention} — новая заявка!" if recruiter_role else "Новая заявка в клан!"

        embed = discord.Embed(title="📩 Новая заявка на вступление", color=discord.Color.gold())
        embed.set_thumbnail(url=interaction.user.display_avatar.url)
        embed.add_field(name="Кандидат", value=f"{interaction.user.mention} (`{interaction.user.name}`)", inline=False)
        embed.add_field(name="Игровой ник", value=self.game_nick.value, inline=True)
        embed.add_field(name="Возраст", value=self.age.value, inline=True)
        embed.add_field(name="Часовой пояс", value=self.timezone.value, inline=True)
        embed.add_field(name="Время игры и онлайн", value=self.online_hours.value, inline=False)
        embed.add_field(name="Стаж, капты и стрельба", value=self.experience.value, inline=False)

        await review_channel.send(content=ping_text, embed=embed, view=ReviewApplicationView(interaction.user, self.game_nick.value), allowed_mentions=discord.AllowedMentions(roles=True))
        await interaction.response.send_message("✅ **Анкета отправлена!** Ожидайте проверки рекрутерами.", ephemeral=True)

class ApplyButtonView(discord.ui.View):
    def __init__(self, review_channel_id: int):
        super().__init__(timeout=None)
        self.review_channel_id = review_channel_id

    @discord.ui.button(label="Подать заявку в клан", style=discord.ButtonStyle.primary, emoji="📝", custom_id="apply_clan_btn")
    async def open_modal(self, interaction: discord.Interaction, button: discord.ui.Button):
        member_role = discord.utils.get(interaction.guild.roles, name=ROLE_MEMBER_NAME)
        if member_role and member_role in interaction.user.roles:
            return await interaction.response.send_message("Ты уже в клане!", ephemeral=True)
        if interaction.user.id in pending_applicants:
            return await interaction.response.send_message("⏳ Твоя заявка уже на рассмотрении!", ephemeral=True)
        modal = ApplicationModal()
        modal.review_channel_id = self.review_channel_id
        await interaction.response.send_modal(modal)

class PurgeKickView(discord.ui.View):
    def __init__(self, candidate_ids: list):
        super().__init__(timeout=600)
        self.candidate_ids = candidate_ids

    @discord.ui.button(label="Снять роль @Боец со всех из списка", style=discord.ButtonStyle.danger, emoji="🧹")
    async def mass_kick(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.user.guild_permissions.administrator:
            return await interaction.response.send_message("⛔ Массовое снятие роли доступно только Администраторам!", ephemeral=True)
        role = discord.utils.get(interaction.guild.roles, name=ROLE_MEMBER_NAME)
        if not role:
            return await interaction.response.send_message(f"Роль `{ROLE_MEMBER_NAME}` не найдена!", ephemeral=True)
        removed_count = 0
        for uid in self.candidate_ids:
            m = interaction.guild.get_member(uid)
            if m and role in m.roles:
                try:
                    await m.remove_roles(role)
                    removed_count += 1
                    try:
                        await m.send(f"🧹 Вы были исключены из основного состава клана на сервере **{interaction.guild.name}** по итогам чистки (неактив).")
                    except Exception:
                        pass
                except Exception:
                    pass
        await interaction.response.edit_message(
            content=f"✅ **Чистка завершена!** Роль `{ROLE_MEMBER_NAME}` снята с **{removed_count}** игроков.",
            view=None
        )
