import json
import os
import time
import discord
from discord import app_commands
from discord.ext import commands

ROLE_MEMBER_NAME = "Боец"
ROLE_RECRUITER_NAME = "Рекрут"
WELCOME_CHANNEL_NAME = "заявка-в-клан"
STATS_FILE = "stats.json"

def load_stats() -> dict:
    if os.path.exists(STATS_FILE):
        try:
            with open(STATS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}

def save_stats(data: dict):
    with open(STATS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

stats_data = load_stats()
voice_sessions = {}

def touch_user(user_id: int, nick: str = None):
    uid = str(user_id)
    if uid not in stats_data:
        stats_data[uid] = {"voice_sec": 0, "capts": 0, "last_seen": time.time(), "game_nick": ""}
    stats_data[uid]["last_seen"] = time.time()
    if nick:
        stats_data[uid]["game_nick"] = nick

def flush_active_voice(guild: discord.Guild):
    now = time.time()
    for uid_str, join_ts in list(voice_sessions.items()):
        member = guild.get_member(int(uid_str))
        if member and member.voice and member.voice.channel and member.voice.channel != guild.afk_channel:
            touch_user(int(uid_str))
            stats_data[uid_str]["voice_sec"] += int(now - join_ts)
            voice_sessions[uid_str] = now
    save_stats(stats_data)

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
        save_stats(stats_data)
        await interaction.response.edit_message(embed=self.create_embed(), view=self)

    @discord.ui.button(label="Выйти с капта", style=discord.ButtonStyle.danger, emoji="❌", custom_id="capt_leave")
    async def leave_capt(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user not in self.roster:
            return await interaction.response.send_message("Тебя и так нет в списке!", ephemeral=True)
        self.roster.remove(interaction.user)
        await interaction.response.edit_message(embed=self.create_embed(), view=self)

pending_applicants = set()

def can_review(member: discord.Member) -> bool:
    if member.guild_permissions.administrator:
        return True
    role = discord.utils.get(member.guild.roles, name=ROLE_RECRUITER_NAME)
    return role in member.roles if role else False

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
        touch_user(self.applicant.id, nick=self.game_nick)
        save_stats(stats_data)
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

class RollcallModal(discord.ui.Modal, title="Перекличка клана Robrun"):
    nick = discord.ui.TextInput(label="Ваш точный ник в игре Robrun", placeholder="Введите ник для сверки со списком клана", max_length=32)

    async def on_submit(self, interaction: discord.Interaction):
        touch_user(interaction.user.id, nick=self.nick.value)
        save_stats(stats_data)
        try:
            await interaction.user.edit(nick=self.nick.value)
        except Exception:
            pass
        self.view_ref.confirmed[interaction.user.id] = self.nick.value
        await self.view_ref.update_msg(interaction)

class RollcallView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.confirmed = {}

    def build_embed(self):
        embed = discord.Embed(
            title="📋 Перекличка состава (Чистка клана)",
            description="Нажмите кнопку ниже и укажите свой актуальный игровой ник в **Robrun**.\nВсе, кто не отметится, будут исключены из клана и Discord!",
            color=discord.Color.orange()
        )
        text = "\n".join([f"{i+1}. <@{uid}> — **{gnick}**" for i, (uid, gnick) in enumerate(self.confirmed.items())]) or "*Пока никто не отметился*"
        embed.add_field(name=f"Отметились ({len(self.confirmed)})", value=text[:1024], inline=False)
        return embed

    async def update_msg(self, interaction: discord.Interaction):
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="Я активен (ввести ник)", style=discord.ButtonStyle.success, emoji="✅", custom_id="rollcall_confirm")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        modal = RollcallModal()
        modal.view_ref = self
        await interaction.response.send_modal(modal)

class ClanBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.members = True
        intents.voice_states = True
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self):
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
            save_stats(stats_data)

    if after.channel and after.channel != afk:
        voice_sessions[uid] = now
        touch_user(member.id)
        save_stats(stats_data)

@bot.tree.command(name="capt", description="Создать сбор на капт")
@app_commands.describe(target="Название бизнеса или района", slots="Количество мест (по умолчанию 12)", time="Время капта")
async def capt(interaction: discord.Interaction, target: str, slots: int = 12, time: str = "Сейчас"):
    role = discord.utils.get(interaction.guild.roles, name=ROLE_MEMBER_NAME)
    role_mention = role.mention if role else f"@{ROLE_MEMBER_NAME}"
    view = CaptView(max_players=slots, title="Сбор на капт Robrun", target=target, time_str=time)
    await interaction.response.send_message(content=f"@everyone {role_mention} — общий сбор на капт (**{target}**)!", embed=view.create_embed(), view=view, allowed_mentions=discord.AllowedMentions(everyone=True, roles=True))

@bot.tree.command(name="recruit", description="Создать панель с кнопкой заявки в клан")
@app_commands.describe(review_channel="Закрытый канал, куда будут приходить анкеты")
async def recruit(interaction: discord.Interaction, review_channel: discord.TextChannel):
    embed = discord.Embed(title="🛡️ Вступление в клан", description="Добро пожаловать! Нажми кнопку **«Подать заявку в клан»** ниже, заполни все 5 пунктов и дождись решения рекрутера.", color=discord.Color.blue())
    await interaction.channel.send(embed=embed, view=ApplyButtonView(review_channel.id))
    await interaction.response.send_message("✅ Панель вступления установлена!", ephemeral=True)

@bot.tree.command(name="activity", description="Показать активность бойцов в войсе и на каптах")
async def activity(interaction: discord.Interaction):
    flush_active_voice(interaction.guild)
    role = discord.utils.get(interaction.guild.roles, name=ROLE_MEMBER_NAME)
    members = role.members if role else [m for m in interaction.guild.members if not m.bot]
    rows = []
    now = time.time()
    for m in members:
        info = stats_data.get(str(m.id), {"voice_sec": 0, "capts": 0, "last_seen": 0, "game_nick": ""})
        hrs = round(info["voice_sec"] / 3600, 1)
        days_ago = int((now - info["last_seen"]) / 86400) if info["last_seen"] else 999
        seen_str = "сегодня" if days_ago == 0 else (f"{days_ago} дн. назад" if days_ago < 900 else "не замечен")
        gnick = f" [{info['game_nick']}]" if info.get("game_nick") else ""
        rows.append((info["voice_sec"], f"• {m.mention}{gnick} — войс: **{hrs} ч.** | капты: **{info['capts']}** | актив: *{seen_str}*"))
    rows.sort(key=lambda x: x[0], reverse=True)
    desc = "\n".join([r[1] for r in rows[:25]]) or "Нет участников с ролью Боец."
    embed = discord.Embed(title="📊 Активность состава клана", description=desc[:4000], color=discord.Color.teal())
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="purge", description="Найти неактивных бойцов для чистки клана")
@app_commands.describe(days="Не заходил больше N дней (по умолчанию 5)", min_hours="Минимум часов в войсе (по умолчанию 1.0)")
async def purge(interaction: discord.Interaction, days: int = 5, min_hours: float = 1.0):
    flush_active_voice(interaction.guild)
    role = discord.utils.get(interaction.guild.roles, name=ROLE_MEMBER_NAME)
    members = role.members if role else [m for m in interaction.guild.members if not m.bot]
    now = time.time()
    to_kick = []
    for m in members:
        info = stats_data.get(str(m.id), {"voice_sec": 0, "capts": 0, "last_seen": 0, "game_nick": ""})
        hrs = round(info["voice_sec"] / 3600, 1)
        days_ago = int((now - info["last_seen"]) / 86400) if info["last_seen"] else 999
        if days_ago >= days or hrs < min_hours:
            seen_str = f"{days_ago} дн. назад" if days_ago < 900 else "вообще не заходил"
            gnick = f" ({info['game_nick']})" if info.get("game_nick") else ""
            to_kick.append(f"❌ {m.mention}{gnick} — войс: **{hrs} ч.**, был: **{seen_str}**")
    text = "\n".join(to_kick[:30]) or "✅ Все бойцы активны и проходят по норме!"
    embed = discord.Embed(title=f"🧹 Кандидаты на кик (неактив > {days} дн. или войс < {min_hours} ч.)", description=text[:4000], color=discord.Color.dark_red())
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="rollcall", description="Запустить перекличку состава с вводом игрового ника")
async def rollcall(interaction: discord.Interaction):
    role = discord.utils.get(interaction.guild.roles, name=ROLE_MEMBER_NAME)
    role_mention = role.mention if role else "@everyone"
    view = RollcallView()
    await interaction.response.send_message(content=f"@everyone {role_mention} — **ПЕРЕКЛИЧКА КЛАНА!**", embed=view.build_embed(), view=view, allowed_mentions=discord.AllowedMentions(everyone=True, roles=True))

@bot.tree.command(name="reset_stats", description="Сбросить статистику войса и каптов после чистки")
@app_commands.checks.has_permissions(administrator=True)
async def reset_stats(interaction: discord.Interaction):
    stats_data.clear()
    save_stats(stats_data)
    await interaction.response.send_message("♻️ Статистика войса и каптов обнулена для нового периода!", ephemeral=True)

token = os.getenv("BOT_TOKEN") or os.getenv("TOKEN") or os.getenv("DISCORD_TOKEN")
bot.run(token)
