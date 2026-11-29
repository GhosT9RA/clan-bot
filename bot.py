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
NEWBIE_IMMUNITY_SEC = 48 * 3600

db_pool = None
stats_data = {}
guild_settings = {}
voice_sessions = {}

async def init_db():
    global db_pool, stats_data, guild_settings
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
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS guild_config (
                guild_id TEXT PRIMARY KEY,
                review_channel_id BIGINT DEFAULT 0
            )
        """)
        await conn.execute("ALTER TABLE clan_users ADD COLUMN IF NOT EXISTS joined_clan_ts DOUBLE PRECISION DEFAULT 0")
        await conn.execute("ALTER TABLE clan_users ADD COLUMN IF NOT EXISTS afk_until DOUBLE PRECISION DEFAULT 0")
        await conn.execute("ALTER TABLE clan_users ADD COLUMN IF NOT EXISTS afk_reason TEXT DEFAULT ''")

        for r in await conn.fetch("SELECT * FROM clan_users"):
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
        for r in await conn.fetch("SELECT * FROM guild_config"):
            guild_settings[int(r["guild_id"])] = r["review_channel_id"]
    print(f"База данных подключена! Профилей: {len(stats_data)}")

async def save_review_channel(guild_id: int, channel_id: int):
    guild_settings[guild_id] = channel_id
    if not db_pool:
        return
    async with db_pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO guild_config (guild_id, review_channel_id) VALUES ($1, $2)
            ON CONFLICT (guild_id) DO UPDATE SET review_channel_id = EXCLUDED.review_channel_id
        """, str(guild_id), channel_id)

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
    def __init__(self, max_players: int = 12, title: str = "Сбор на капт Robrun", target: str = "", time_str: str = "Сейчас"):
        super().__init__(timeout=None)
        self.max_players = max_players
        self.title = title
        self.target = target
        self.time_str = time_str

    def create_embed(self, roster_ids: list):
        embed = discord.Embed(
            title=f"⚔️ {self.title}",
            description=f"**Бизнес / Район:** {self.target}\n**Время:** {self.time_str}\n**Формат:** {self.max_players}x{self.max_players}",
            color=discord.Color.red()
        )
        lines = [f"{i+1} - <@{roster_ids[i]}>" if i < len(roster_ids) else f"{i+1} - *Пусто*" for i in range(self.max_players)]
        embed.add_field(name=f"Состав ({len(roster_ids)}/{self.max_players})", value="\n".join(lines), inline=False)
        return embed

    def parse_message(self, message: discord.Message):
        embed = message.embeds[0]
        field_lines = embed.fields[0].value.splitlines()
        max_p = len(field_lines)
        roster_ids = []
        for line in field_lines:
            if "<@" in line:
                uid_str = line.split("<@")[1].split(">")[0].replace("!", "")
                if uid_str.isdigit():
                    roster_ids.append(int(uid_str))
        return embed, max_p, roster_ids

    def rebuild_embed(self, old_embed: discord.Embed, max_p: int, roster_ids: list):
        lines = [f"{i+1} - <@{roster_ids[i]}>" if i < len(roster_ids) else f"{i+1} - *Пусто*" for i in range(max_p)]
        old_embed.set_field_at(0, name=f"Состав ({len(roster_ids)}/{max_p})", value="\n".join(lines), inline=False)
        return old_embed

    @discord.ui.button(label="Записаться на капт", style=discord.ButtonStyle.success, emoji="⚔️", custom_id="capt_join")
    async def join_capt(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed, max_p, roster_ids = self.parse_message(interaction.message)
        if interaction.user.id in roster_ids:
            return await interaction.response.send_message("Ты уже записан на капт!", ephemeral=True)
        if len(roster_ids) >= max_p:
            return await interaction.response.send_message("Все места заняты!", ephemeral=True)
        roster_ids.append(interaction.user.id)
        touch_user(interaction.user.id)
        stats_data[str(interaction.user.id)]["capts"] += 1
        await sync_user_db(interaction.user.id)
        await interaction.response.edit_message(embed=self.rebuild_embed(embed, max_p, roster_ids), view=self)

    @discord.ui.button(label="Выйти с капта", style=discord.ButtonStyle.danger, emoji="❌", custom_id="capt_leave")
    async def leave_capt(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed, max_p, roster_ids = self.parse_message(interaction.message)
        if interaction.user.id not in roster_ids:
            return await interaction.response.send_message("Тебя и так нет в списке!", ephemeral=True)
        roster_ids.remove(interaction.user.id)
        await interaction.response.edit_message(embed=self.rebuild_embed(embed, max_p, roster_ids), view=self)

    @discord.ui.button(label="Кто не в войсе?", style=discord.ButtonStyle.secondary, emoji="🔍", custom_id="capt_check_voice")
    async def check_voice(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not can_review(interaction.user):
            return await interaction.response.send_message("⛔ Проверять войс могут только офицеры/рекрутеры!", ephemeral=True)
        _, _, roster_ids = self.parse_message(interaction.message)
        if not roster_ids:
            return await interaction.response.send_message("Список на капт пока пуст.", ephemeral=True)
        missing = []
        for uid in roster_ids:
            member = interaction.guild.get_member(uid)
            if not member or not member.voice or not member.voice.channel or member.voice.channel == interaction.guild.afk_channel:
                missing.append(f"<@{uid}>")
        if not missing:
            return await interaction.response.send_message("✅ **Все записавшиеся уже сидят в голосовых каналах!**", ephemeral=True)
        await interaction.response.send_message(
            content=f"🔊 **Срочно зайти в войс на капт:** {', '.join(missing)}",
            allowed_mentions=discord.AllowedMentions(users=True)
        )

pending_applicants = set()

class ReviewApplicationView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    def extract_applicant(self, interaction: discord.Interaction):
        embed = interaction.message.embeds[0]
        cand_val = embed.fields[0].value
        uid_str = cand_val.split("<@")[1].split(">")[0].replace("!", "")
        game_nick = embed.fields[1].value
        applicant = interaction.guild.get_member(int(uid_str))
        return embed, int(uid_str), applicant, game_nick

    @discord.ui.button(label="Принять в клан", style=discord.ButtonStyle.success, emoji="✅", custom_id="app_accept_persist")
    async def accept_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not can_review(interaction.user):
            return await interaction.response.send_message(f"⛔ Нужна роль `{ROLE_RECRUITER_NAME}`!", ephemeral=True)
        embed, uid, applicant, game_nick = self.extract_applicant(interaction)
        pending_applicants.discard(uid)
        if not applicant:
            return await interaction.response.send_message("Кандидат уже вышел с сервера.", ephemeral=True)
        role = discord.utils.get(interaction.guild.roles, name=ROLE_MEMBER_NAME)
        if not role:
            return await interaction.response.send_message(f"Ошибка: роль `{ROLE_MEMBER_NAME}` не найдена!", ephemeral=True)
        try:
            await applicant.add_roles(role)
        except discord.Forbidden:
            return await interaction.response.send_message("Ошибка прав: перетащите роль бота ВЫШЕ роли 'Боец'!", ephemeral=True)
        try:
            await applicant.edit(nick=game_nick)
        except Exception:
            pass
        touch_user(applicant.id, nick=game_nick, set_joined=True)
        await sync_user_db(applicant.id)
        try:
            await applicant.send(f"🎉 Ваша заявка на сервере **{interaction.guild.name}** одобрена! Доступ открыт.")
        except Exception:
            pass
        embed.color = discord.Color.green()
        embed.add_field(name="Решение", value=f"✅ Принят (проверил {interaction.user.mention})", inline=False)
        await interaction.response.edit_message(embed=embed, view=None)

    @discord.ui.button(label="Отклонить", style=discord.ButtonStyle.danger, emoji="❌", custom_id="app_reject_persist")
    async def reject_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not can_review(interaction.user):
            return await interaction.response.send_message(f"⛔ Нужна роль `{ROLE_RECRUITER_NAME}`!", ephemeral=True)
        embed, uid, applicant, _ = self.extract_applicant(interaction)
        pending_applicants.discard(uid)
        if applicant:
            try:
                await applicant.send(f"❌ Ваша заявка в клан на сервере **{interaction.guild.name}** отклонена.")
            except Exception:
                pass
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
        rev_id = guild_settings.get(interaction.guild.id, 0)
        review_channel = interaction.guild.get_channel(rev_id) if rev_id else None
        if not review_channel:
            return await interaction.response.send_message("Ошибка: канал заявок не настроен. Администратор должен 1 раз прописать `/recruit`.", ephemeral=True)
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

        await review_channel.send(content=ping_text, embed=embed, view=ReviewApplicationView(), allowed_mentions=discord.AllowedMentions(roles=True))
        await interaction.response.send_message("✅ **Анкета отправлена!** Ожидайте проверки рекрутерами.", ephemeral=True)

class ApplyButtonView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Подать заявку в клан", style=discord.ButtonStyle.primary, emoji="📝", custom_id="apply_clan_btn")
    async def open_modal(self, interaction: discord.Interaction, button: discord.ui.Button):
        member_role = discord.utils.get(interaction.guild.roles, name=ROLE_MEMBER_NAME)
        if member_role and member_role in interaction.user.roles:
            return await interaction.response.send_message("Ты уже в клане!", ephemeral=True)
        if interaction.user.id in pending_applicants:
            return await interaction.response.send_message("⏳ Твоя заявка уже на рассмотрении!", ephemeral=True)
        await interaction.response.send_modal(ApplicationModal())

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

class RollcallModal(discord.ui.Modal, title="Перекличка клана Robrun"):
    nick = discord.ui.TextInput(label="Ваш точный ник в игре Robrun", placeholder="Введите ник для сверки со списком клана", max_length=32)

    async def on_submit(self, interaction: discord.Interaction):
        touch_user(interaction.user.id, nick=self.nick.value)
        await sync_user_db(interaction.user.id)
        try:
            await interaction.user.edit(nick=self.nick.value)
        except Exception:
            pass
        embed = interaction.message.embeds[0]
        current_val = embed.fields[0].value
        lines = [] if "Пока никто" in current_val else current_val.splitlines()
        lines = [l for l in lines if f"<@{interaction.user.id}>" not in l]
        lines.append(f"{len(lines)+1}. <@{interaction.user.id}> — **{self.nick.value}**")
        embed.set_field_at(0, name=f"Отметились ({len(lines)})", value="\n".join(lines)[:1024], inline=False)
        await interaction.response.edit_message(embed=embed, view=RollcallView())

class RollcallView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    def build_embed(self):
        embed = discord.Embed(
            title="📋 Перекличка состава (Чистка клана)",
            description="Нажмите кнопку ниже и укажите свой актуальный игровой ник в **Robrun**.\nВсе, кто не отметится, будут исключены из клана и Discord!",
            color=discord.Color.orange()
        )
        embed.add_field(name="Отметились (0)", value="*Пока никто не отметился*", inline=False)
        return embed

    @discord.ui.button(label="Я активен (ввести ник)", style=discord.ButtonStyle.success, emoji="✅", custom_id="rollcall_confirm")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(RollcallModal())

class ClanBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.members = True
        intents.voice_states = True
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self):
        await init_db()
        self.add_view(CaptView())
        self.add_view(ApplyButtonView())
        self.add_view(ReviewApplicationView())
        self.add_view(RollcallView())
        await self.tree.sync()

bot = ClanBot()

@bot.event
async def on_ready():
    now = time.time()
    for guild in bot.guilds:
        for vc in guild.voice_channels:
            if vc != guild.afk_channel:
                for m in vc.members:
                    if not m.bot:
                        voice_sessions[str(m.id)] = now
    print(f"Бот запущен как {bot.user}")

@bot.event
async def on_member_join(member: discord.Member):
    channel = discord.utils.get(member.guild.text_channels, name=WELCOME_CHANNEL_NAME)
    if channel:
        await channel.send(f"👋 Привет, {member.mention}! Нажми кнопку **«Подать заявку в клан»** выше и заполни анкету.", delete_after=60)

@bot.event
async def on_voice_state_update(member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
    if member.bot:
        return
    uid = str(member.id)
    now = time.time()
    afk = member.guild.afk_channel
    if uid in voice_sessions:
        elapsed = int(now - voice_sessions.pop(uid))
        if elapsed > 0:
            touch_user(member.id)
            stats_data[uid]["voice_sec"] += elapsed
            await sync_user_db(member.id)
    if after.channel and after.channel != afk:
        voice_sessions[uid] = now
        touch_user(member.id)
        await sync_user_db(member.id)

@bot.tree.command(name="capt", description="Создать сбор на капт")
@app_commands.describe(target="Название бизнеса или района", slots="Количество мест (по умолчанию 12)", time="Время капта")
async def capt(interaction: discord.Interaction, target: str, slots: int = 12, time: str = "Сейчас"):
    role = discord.utils.get(interaction.guild.roles, name=ROLE_MEMBER_NAME)
    role_mention = role.mention if role else f"@{ROLE_MEMBER_NAME}"
    view = CaptView(max_players=slots, title="Сбор на капт Robrun", target=target, time_str=time)
    await interaction.response.send_message(content=f"@everyone {role_mention} — общий сбор на капт (**{target}**)!", embed=view.create_embed([]), view=view, allowed_mentions=discord.AllowedMentions(everyone=True, roles=True))

@bot.tree.command(name="recruit", description="Создать панель с кнопкой заявки в клан")
@app_commands.describe(review_channel="Закрытый канал, куда будут приходить анкеты")
async def recruit(interaction: discord.Interaction, review_channel: discord.TextChannel):
    await save_review_channel(interaction.guild.id, review_channel.id)
    embed = discord.Embed(title="🛡️ Вступление в клан", description="Добро пожаловать! Нажми кнопку **«Подать заявку в клан»** ниже, заполни все 5 пунктов и дождись решения рекрутера.", color=discord.Color.blue())
    await interaction.channel.send(embed=embed, view=ApplyButtonView())
    await interaction.response.send_message("✅ Вечная панель вступления установлена!", ephemeral=True)

@bot.tree.command(name="afk", description="Взять отпуск (защита от кика при чистке /purge)")
@app_commands.describe(days="На сколько дней отпуск (от 1 до 7)", reason="Причина отсутствия")
async def afk_cmd(interaction: discord.Interaction, days: int, reason: str):
    if days < 1 or days > 7:
        return await interaction.response.send_message("⚠️ Отпуск можно взять от 1 до 7 дней (если нужно больше — согласуйте с лидером).", ephemeral=True)
    touch_user(interaction.user.id)
    uid = str(interaction.user.id)
    until_ts = time.time() + days * 86400
    stats_data[uid]["afk_until"] = until_ts
    stats_data[uid]["afk_reason"] = reason
    await sync_user_db(interaction.user.id)
    date_str = f"<t:{int(until_ts)}:D>"
    await interaction.response.send_message(f"🏖️ **Отпуск оформлен!** {interaction.user.mention} освобожден от нормы онлайна до {date_str}.\n**Причина:** {reason}")

@bot.tree.command(name="unafk", description="Досрочно выйти из отпуска")
async def unafk_cmd(interaction: discord.Interaction):
    uid = str(interaction.user.id)
    if uid in stats_data and stats_data[uid].get("afk_until", 0) > time.time():
        stats_data[uid]["afk_until"] = 0
        stats_data[uid]["afk_reason"] = ""
        await sync_user_db(interaction.user.id)
        return await interaction.response.send_message(f"✅ {interaction.user.mention} вернулся из отпуска в строй!")
    await interaction.response.send_message("Ты сейчас не в отпуске.", ephemeral=True)

@bot.tree.command(name="warn", description="Выдать клановый варн игроку (3/3 = снятие роли Боец)")
@app_commands.describe(member="Игрок клана", reason="Причина выговора")
async def warn_user(interaction: discord.Interaction, member: discord.Member, reason: str):
    if not can_review(interaction.user):
        return await interaction.response.send_message("⛔ У вас нет прав для выдачи варнов!", ephemeral=True)
    touch_user(member.id)
    uid = str(member.id)
    stats_data[uid]["warns"].append({"reason": reason, "by": interaction.user.name, "ts": int(time.time())})
    await sync_user_db(member.id)
    count = len(stats_data[uid]["warns"])
    kicked_text = ""
    if count >= MAX_WARNS:
        role = discord.utils.get(interaction.guild.roles, name=ROLE_MEMBER_NAME)
        if role and role in member.roles:
            try:
                await member.remove_roles(role)
                kicked_text = f"\n🚨 **Лимит {MAX_WARNS}/{MAX_WARNS} варнов! Роль `{ROLE_MEMBER_NAME}` снята автоматически.**"
            except Exception:
                kicked_text = f"\n⚠️ **Лимит {MAX_WARNS}/{MAX_WARNS} варнов, но не удалось снять роль.**"
    try:
        await member.send(f"⚠️ Вам выдан клановый варн (**{count}/{MAX_WARNS}**) на сервере **{interaction.guild.name}**.\n**Причина:** {reason}{kicked_text}")
    except Exception:
        pass
    embed = discord.Embed(
        title="⚠️ Выдан клановый варн",
        description=f"**Боец:** {member.mention}\n**Счетчик:** `{count}/{MAX_WARNS}`\n**Причина:** {reason}\n**Выдал:** {interaction.user.mention}{kicked_text}",
        color=discord.Color.orange() if count < MAX_WARNS else discord.Color.dark_red()
    )
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="unwarn", description="Снять один варн с игрока")
@app_commands.describe(member="Игрок клана")
async def unwarn_user(interaction: discord.Interaction, member: discord.Member):
    if not can_review(interaction.user):
        return await interaction.response.send_message("⛔ У вас нет прав для снятия варнов!", ephemeral=True)
    uid = str(member.id)
    if uid not in stats_data or not stats_data[uid]["warns"]:
        return await interaction.response.send_message(f"У {member.mention} нет активных варнов.", ephemeral=True)
    removed = stats_data[uid]["warns"].pop()
    await sync_user_db(member.id)
    count = len(stats_data[uid]["warns"])
    await interaction.response.send_message(f"✅ Снят 1 варн с {member.mention} (было: *{removed['reason']}*). Текущий счетчик: **{count}/{MAX_WARNS}**.")

@bot.tree.command(name="warns", description="Посмотреть активные варны игрока")
@app_commands.describe(member="Игрок клана")
async def view_warns(interaction: discord.Interaction, member: discord.Member):
    uid = str(member.id)
    warns_list = stats_data.get(uid, {}).get("warns", [])
    if not warns_list:
        return await interaction.response.send_message(f"✅ У {member.mention} нет варнов (`0/{MAX_WARNS}`).")
    lines = [f"**{i+1}.** {w['reason']} *(выдал {w['by']})*" for i, w in enumerate(warns_list)]
    embed = discord.Embed(title=f"⚠️ Варны {member.display_name} ({len(warns_list)}/{MAX_WARNS})", description="\n".join(lines), color=discord.Color.gold())
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="activity", description="Показать активность бойцов в войсе и на каптах")
async def activity(interaction: discord.Interaction):
    await flush_active_voice(interaction.guild)
    role = discord.utils.get(interaction.guild.roles, name=ROLE_MEMBER_NAME)
    members = role.members if role else [m for m in interaction.guild.members if not m.bot]
    rows = []
    now = time.time()
    for m in members:
        info = stats_data.get(str(m.id), {"voice_sec": 0, "capts": 0, "last_seen": 0, "game_nick": "", "warns": [], "afk_until": 0})
        hrs = round(info["voice_sec"] / 3600, 1)
        days_ago = int((now - info["last_seen"]) / 86400) if info["last_seen"] else 999
        seen_str = "сегодня" if days_ago == 0 else (f"{days_ago} дн. назад" if days_ago < 900 else "не замечен")
        gnick = f" [{info['game_nick']}]" if info.get("game_nick") else ""
        w_cnt = len(info.get("warns", []))
        afk_tag = " 🏖️" if info.get("afk_until", 0) > now else ""
        rows.append((info["voice_sec"], f"• {m.mention}{gnick}{afk_tag} — войс: **{hrs} ч.** | капты: **{info['capts']}** | варны: **{w_cnt}/{MAX_WARNS}** | *{seen_str}*"))
    rows.sort(key=lambda x: x[0], reverse=True)
    desc = "\n".join([r[1] for r in rows[:25]]) or "Нет участников с ролью Боец."
    embed = discord.Embed(title="📊 Активность состава клана", description=desc[:4000], color=discord.Color.teal())
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="purge", description="Найти неактивных бойцов для чистки (новички < 2 дн. и отпускники защищены)")
@app_commands.describe(days="Не заходил больше N дней (по умолчанию 5)", min_hours="Минимум часов в войсе (по умолчанию 1.0)")
async def purge(interaction: discord.Interaction, days: int = 5, min_hours: float = 1.0):
    await flush_active_voice(interaction.guild)
    role = discord.utils.get(interaction.guild.roles, name=ROLE_MEMBER_NAME)
    members = role.members if role else [m for m in interaction.guild.members if not m.bot]
    now = time.time()
    to_kick = []
    candidate_ids = []
    skipped_new = 0
    skipped_afk = 0

    for m in members:
        info = stats_data.get(str(m.id), {"voice_sec": 0, "capts": 0, "last_seen": 0, "game_nick": "", "joined_clan_ts": 0, "afk_until": 0})
        if info.get("afk_until", 0) > now:
            skipped_afk += 1
            continue
        joined_ts = info.get("joined_clan_ts", 0) or (m.joined_at.timestamp() if m.joined_at else 0)
        if joined_ts and (now - joined_ts) < NEWBIE_IMMUNITY_SEC:
            skipped_new += 1
            continue
        hrs = round(info["voice_sec"] / 3600, 1)
        days_ago = int((now - info["last_seen"]) / 86400) if info["last_seen"] else 999
        if days_ago >= days or hrs < min_hours:
            seen_str = f"{days_ago} дн. назад" if days_ago < 900 else "вообще не заходил"
            gnick = f" ({info['game_nick']})" if info.get("game_nick") else ""
            to_kick.append(f"❌ {m.mention}{gnick} — войс: **{hrs} ч.**, был: **{seen_str}**")
            candidate_ids.append(m.id)

    footer_note = f"\n\n🛡️ *Пропущено: новичков (< 2 дн.) — {skipped_new}, в отпуске — {skipped_afk}*"
    if not to_kick:
        embed = discord.Embed(title="🧹 Чистка состава", description=f"✅ Все бойцы активны и проходят по норме!{footer_note}", color=discord.Color.green())
        return await interaction.response.send_message(embed=embed)

    text = "\n".join(to_kick[:30]) + footer_note
    embed = discord.Embed(title=f"🧹 Кандидаты на кик (неактив > {days} дн. или войс < {min_hours} ч.)", description=text[:4000], color=discord.Color.dark_red())
    await interaction.response.send_message(embed=embed, view=PurgeKickView(candidate_ids))

@bot.tree.command(name="rollcall", description="Запустить перекличку состава с вводом игрового ника")
async def rollcall(interaction: discord.Interaction):
    role = discord.utils.get(interaction.guild.roles, name=ROLE_MEMBER_NAME)
    role_mention = role.mention if role else "@everyone"
    view = RollcallView()
    await interaction.response.send_message(content=f"@everyone {role_mention} — **ПЕРЕКЛИЧКА КЛАНА!**", embed=view.build_embed(), view=view, allowed_mentions=discord.AllowedMentions(everyone=True, roles=True))

@bot.tree.command(name="reset_stats", description="Сбросить статистику войса и каптов после чистки")
@app_commands.checks.has_permissions(administrator=True)
async def reset_stats(interaction: discord.Interaction):
    for uid in stats_data:
        stats_data[uid]["voice_sec"] = 0
        stats_data[uid]["capts"] = 0
        await sync_user_db(int(uid))
    await interaction.response.send_message("♻️ Статистика войса и каптов обнулена (варны, отпуска и ники сохранены)!", ephemeral=True)

token = (os.getenv("DISCORD_BOT_TOKEN") or os.getenv("DISCORD_TOKEN") or "").strip()
bot.run(token)
