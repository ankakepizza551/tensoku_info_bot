import datetime
import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands
from admin_group import admin_subgroup, attach_admin_subgroups, detach_admin_subgroups

import config
import database.db_manager as db

logger = logging.getLogger("TensokuMatchBot")

JST = datetime.timezone(datetime.timedelta(hours=9))
WEEKDAYS_JP = ["月", "火", "水", "木", "金", "土", "日"]

NO_EDIT_PERMISSION_MESSAGE = "❌ 予定を編集できるのは運営メンバーだけです。"


def _can_edit_calendar(interaction: discord.Interaction) -> bool:
    """サーバー管理権限を持つ人、または CALENDAR_EDITOR_ROLE_ID のロールを持つ人だけ編集できる"""
    member = interaction.user
    if not isinstance(member, discord.Member):
        return False
    if member.guild_permissions.manage_guild:
        return True
    role_id = config.CALENDAR_EDITOR_ROLE_ID
    return bool(role_id) and any(r.id == role_id for r in member.roles)


async def _deny_calendar_edit(interaction: discord.Interaction) -> None:
    await interaction.response.send_message(NO_EDIT_PERMISSION_MESSAGE, ephemeral=True)


async def get_calendar_events(guild_id: int, year: int, month: int) -> list:
    """カレンダーに表示する予定。登録された予定に、毎週のHOT TIMEを加える"""
    start = datetime.date(year, month, 1)
    end = datetime.date(year + (month == 12), month % 12 + 1, 1)
    events = await db.get_events(guild_id)
    return events + await db.get_hot_time_calendar_events(guild_id, start, end)


def build_calendar_embed(year: int, month: int, events: list) -> discord.Embed:
    now = datetime.datetime.now(JST)
    month_events = [
        e for e in events
        if e["date"].startswith(f"{year:04d}-{month:02d}-")
    ]
    month_events.sort(key=lambda e: (e["date"], e["time"] or ""))

    lines = []
    for e in month_events:
        dt = datetime.datetime.strptime(e["date"], "%Y-%m-%d")
        wd = WEEKDAYS_JP[dt.weekday()]
        if e.get("recurring"):
            icon = "🔥"
        else:
            icon = "🟢" if e["type"] == "online" else "🔴"
        hosted_tag = "" if e.get("hosted", "internal") == "internal" else "🌐 "
        line = f"{icon} **{month}/{dt.day}({wd})"
        if e["time"]:
            line += f" {e['time']}"
        line += f"** {hosted_tag}{e['name']}"
        if e["location"]:
            line += f"\n　📍 {e['location']}"
        if e["url"]:
            line += f"\n　🔗 [詳細]({e['url']})"
        lines.append(line)

    description = "\n\n".join(lines) if lines else "今月のイベントはありません。"
    embed = discord.Embed(
        title=f"📅 {year}年{month}月 イベントカレンダー",
        description=description,
        color=discord.Color.from_rgb(52, 152, 219),
    )
    embed.set_footer(text=f"最終更新: {now.strftime('%Y-%m-%d %H:%M')} JST")
    return embed


class CalendarView(discord.ui.View):
    def __init__(self, year: int, month: int, guild_id: int):
        super().__init__(timeout=None)
        self.year = year
        self.month = month
        self.guild_id = guild_id

        prev_btn = discord.ui.Button(
            label="◀ 前月",
            style=discord.ButtonStyle.secondary,
            custom_id=f"calendar_prev_{guild_id}",
        )
        today_btn = discord.ui.Button(
            label="今月",
            style=discord.ButtonStyle.primary,
            custom_id=f"calendar_today_{guild_id}",
        )
        next_btn = discord.ui.Button(
            label="翌月 ▶",
            style=discord.ButtonStyle.secondary,
            custom_id=f"calendar_next_{guild_id}",
        )
        prev_btn.callback = self._prev_month
        today_btn.callback = self._this_month
        next_btn.callback = self._next_month
        self.add_item(prev_btn)
        self.add_item(today_btn)
        self.add_item(next_btn)
        if config.CALENDAR_WEB_URL:
            self.add_item(discord.ui.Button(
                label="Web版を開く",
                style=discord.ButtonStyle.link,
                url=config.CALENDAR_WEB_URL,
            ))

    async def _refresh(self, interaction: discord.Interaction, year: int, month: int):
        self.year = year
        self.month = month
        await db.update_calendar_display(self.guild_id, year, month)
        events = await get_calendar_events(self.guild_id, year, month)
        embed = build_calendar_embed(year, month, events)
        await interaction.response.edit_message(embed=embed, view=self)

    async def _prev_month(self, interaction: discord.Interaction):
        y, m = (self.year - 1, 12) if self.month == 1 else (self.year, self.month - 1)
        await self._refresh(interaction, y, m)

    async def _this_month(self, interaction: discord.Interaction):
        now = datetime.datetime.now(JST)
        await self._refresh(interaction, now.year, now.month)

    async def _next_month(self, interaction: discord.Interaction):
        y, m = (self.year + 1, 1) if self.month == 12 else (self.year, self.month + 1)
        await self._refresh(interaction, y, m)


# ─────────────────────────────────────────────
#  イベント追加モーダル
# ─────────────────────────────────────────────

class AddEventModal(discord.ui.Modal):
    def __init__(self, event_type: str, hosted: str = "internal"):
        label = "🟢 オン大会を追加" if event_type == "online" else "🔴 オフ大会を追加"
        if hosted == "external":
            label += "（外部）"
        super().__init__(title=label)
        self.event_type = event_type
        self.hosted = hosted

        self.date_input = discord.ui.TextInput(
            label="日付（必須）",
            placeholder="例: 2026-07-15 または 2026/07/15",
            required=True,
            max_length=10,
        )
        self.name_input = discord.ui.TextInput(
            label="大会名（必須）",
            placeholder="例: 第○回天則杯",
            required=True,
            max_length=100,
        )
        self.time_input = discord.ui.TextInput(
            label="開始時間（省略可）",
            placeholder="例: 14:00",
            required=False,
            max_length=5,
        )
        self.location_input = discord.ui.TextInput(
            label="場所（省略可）",
            placeholder="例: オンライン / ○○会館",
            required=False,
            max_length=100,
        )
        self.url_input = discord.ui.TextInput(
            label="詳細URL（省略可）",
            placeholder="https://...",
            required=False,
            max_length=200,
        )
        self.add_item(self.date_input)
        self.add_item(self.name_input)
        self.add_item(self.time_input)
        self.add_item(self.location_input)
        self.add_item(self.url_input)

    async def on_submit(self, interaction: discord.Interaction):
        parsed_date = None
        for fmt in ("%Y-%m-%d", "%Y/%m/%d"):
            try:
                parsed_date = datetime.datetime.strptime(self.date_input.value.strip(), fmt)
                break
            except ValueError:
                continue
        if not parsed_date:
            await interaction.response.send_message(
                "❌ 日付の形式が正しくありません。`YYYY-MM-DD` の形式で入力してください。", ephemeral=True
            )
            return

        time_val = self.time_input.value.strip() or None
        if time_val:
            try:
                datetime.datetime.strptime(time_val, "%H:%M")
            except ValueError:
                await interaction.response.send_message(
                    "❌ 時間の形式が正しくありません。`HH:MM` の形式で入力してください。", ephemeral=True
                )
                return

        date_str = parsed_date.strftime("%Y-%m-%d")
        await db.add_event(
            guild_id=interaction.guild_id,
            date=date_str,
            name=self.name_input.value.strip(),
            type=self.event_type,
            time=time_val,
            location=self.location_input.value.strip() or None,
            url=self.url_input.value.strip() or None,
            hosted=self.hosted,
        )

        cog = interaction.client.cogs.get("CalendarCog")
        if cog:
            await cog._refresh_calendar(interaction.guild_id)

        icon = "🟢" if self.event_type == "online" else "🔴"
        hosted_label = "外部イベント" if self.hosted == "external" else "コソ練主催"
        await interaction.response.send_message(
            f"✅ {icon} **{date_str} {self.name_input.value.strip()}**（{hosted_label}）を追加しました。", ephemeral=True
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        if not interaction.response.is_done():
            await interaction.response.send_message("❌ エラーが発生しました。", ephemeral=True)


# ─────────────────────────────────────────────
#  イベント編集モーダル
# ─────────────────────────────────────────────

class EditEventModal(discord.ui.Modal):
    def __init__(self, event: dict):
        self.event_id = event["event_id"]
        self.guild_id = event["guild_id"]
        icon = "🟢" if event["type"] == "online" else "🔴"
        hosted_label = "外部" if event.get("hosted", "internal") == "external" else "コソ練"
        super().__init__(title=f"{icon} イベントを編集（{hosted_label}）")

        self.date_input = discord.ui.TextInput(
            label="日付（必須）",
            default=event["date"],
            required=True,
            max_length=10,
        )
        self.name_input = discord.ui.TextInput(
            label="大会名（必須）",
            default=event["name"],
            required=True,
            max_length=100,
        )
        self.time_input = discord.ui.TextInput(
            label="開始時間（省略可）",
            default=event["time"] or "",
            required=False,
            max_length=5,
        )
        self.location_input = discord.ui.TextInput(
            label="場所（省略可）",
            default=event["location"] or "",
            required=False,
            max_length=100,
        )
        self.url_input = discord.ui.TextInput(
            label="詳細URL（省略可）",
            default=event["url"] or "",
            required=False,
            max_length=200,
        )
        self.add_item(self.date_input)
        self.add_item(self.name_input)
        self.add_item(self.time_input)
        self.add_item(self.location_input)
        self.add_item(self.url_input)

    async def on_submit(self, interaction: discord.Interaction):
        parsed_date = None
        for fmt in ("%Y-%m-%d", "%Y/%m/%d"):
            try:
                parsed_date = datetime.datetime.strptime(self.date_input.value.strip(), fmt)
                break
            except ValueError:
                continue
        if not parsed_date:
            await interaction.response.send_message(
                "❌ 日付の形式が正しくありません。`YYYY-MM-DD` の形式で入力してください。", ephemeral=True
            )
            return

        time_val = self.time_input.value.strip() or None
        if time_val:
            try:
                datetime.datetime.strptime(time_val, "%H:%M")
            except ValueError:
                await interaction.response.send_message(
                    "❌ 時間の形式が正しくありません。`HH:MM` の形式で入力してください。", ephemeral=True
                )
                return

        date_str = parsed_date.strftime("%Y-%m-%d")
        name = self.name_input.value.strip()
        success = await db.update_event(self.event_id, self.guild_id, {
            "date": date_str,
            "name": name,
            "time": time_val,
            "location": self.location_input.value.strip() or None,
            "url": self.url_input.value.strip() or None,
        })
        if not success:
            await interaction.response.send_message(
                "❌ 更新できませんでした。イベントが既に削除された可能性があります。", ephemeral=True
            )
            return

        cog = interaction.client.cogs.get("CalendarCog")
        if cog:
            await cog._refresh_calendar(self.guild_id)

        await interaction.response.send_message(
            f"✅ **{date_str} {name}** を更新しました。", ephemeral=True
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        if not interaction.response.is_done():
            await interaction.response.send_message("❌ エラーが発生しました。", ephemeral=True)


# ─────────────────────────────────────────────
#  イベント編集セレクトView
# ─────────────────────────────────────────────

class EditEventSelectView(discord.ui.View):
    def __init__(self, events: list, guild_id: int):
        super().__init__(timeout=60)
        self.guild_id = guild_id
        self.events_by_id = {e["event_id"]: e for e in events}

        options = []
        for e in events[:25]:
            icon = "🟢" if e["type"] == "online" else "🔴"
            hosted_tag = "" if e.get("hosted", "internal") == "internal" else "[外部] "
            label = f"{hosted_tag}{e['date']} {e['name']}"
            options.append(discord.SelectOption(
                label=label[:100],
                value=str(e["event_id"]),
                emoji=icon,
            ))

        self._select = discord.ui.Select(
            placeholder="編集するイベントを選択...",
            options=options,
        )
        self._select.callback = self._select_callback
        self.add_item(self._select)

    async def _select_callback(self, interaction: discord.Interaction):
        event_id = int(self._select.values[0])
        event = self.events_by_id.get(event_id)
        if not event:
            await interaction.response.edit_message(content="❌ イベントが見つかりません。", view=None)
            return
        await interaction.response.send_modal(EditEventModal(event))
        self.stop()


# ─────────────────────────────────────────────
#  イベント削除セレクトView
# ─────────────────────────────────────────────

class RemoveEventSelectView(discord.ui.View):
    def __init__(self, events: list, guild_id: int):
        super().__init__(timeout=60)
        self.guild_id = guild_id

        options = []
        for e in events[:25]:
            icon = "🟢" if e["type"] == "online" else "🔴"
            hosted_tag = "" if e.get("hosted", "internal") == "internal" else "[外部] "
            label = f"{hosted_tag}{e['date']} {e['name']}"
            options.append(discord.SelectOption(
                label=label[:100],
                value=str(e["event_id"]),
                emoji=icon,
            ))

        self._select = discord.ui.Select(
            placeholder="削除するイベントを選択...",
            options=options,
        )
        self._select.callback = self._select_callback
        self.add_item(self._select)

    async def _select_callback(self, interaction: discord.Interaction):
        event_id = int(self._select.values[0])
        success = await db.delete_event(event_id, self.guild_id)
        if not success:
            await interaction.response.edit_message(content="❌ 削除に失敗しました。", view=None)
            return

        cog = interaction.client.cogs.get("CalendarCog")
        if cog:
            await cog._refresh_calendar(self.guild_id)

        await interaction.response.edit_message(content="✅ イベントを削除しました。", view=None)
        self.stop()


# ─────────────────────────────────────────────
#  カレンダー管理パネルView
# ─────────────────────────────────────────────

class CalendarManagePanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

        add_online_internal = discord.ui.Button(
            label="🟢 オン(コソ練)",
            style=discord.ButtonStyle.success,
            custom_id="cal_add_online_internal",
        )
        add_online_internal.callback = self._make_add_callback("online", "internal")

        add_online_external = discord.ui.Button(
            label="🟢 オン(外部)",
            style=discord.ButtonStyle.primary,
            custom_id="cal_add_online_external",
        )
        add_online_external.callback = self._make_add_callback("online", "external")

        add_offline_internal = discord.ui.Button(
            label="🔴 オフ(コソ練)",
            style=discord.ButtonStyle.danger,
            custom_id="cal_add_offline_internal",
        )
        add_offline_internal.callback = self._make_add_callback("offline", "internal")

        add_offline_external = discord.ui.Button(
            label="🔴 オフ(外部)",
            style=discord.ButtonStyle.secondary,
            custom_id="cal_add_offline_external",
        )
        add_offline_external.callback = self._make_add_callback("offline", "external")

        edit = discord.ui.Button(
            label="✏️ イベントを編集",
            style=discord.ButtonStyle.primary,
            custom_id="cal_edit",
            row=1,
        )
        edit.callback = self._edit

        remove = discord.ui.Button(
            label="🗑️ イベントを削除",
            style=discord.ButtonStyle.secondary,
            custom_id="cal_remove",
            row=1,
        )
        remove.callback = self._remove

        self.add_item(add_online_internal)
        self.add_item(add_online_external)
        self.add_item(add_offline_internal)
        self.add_item(add_offline_external)
        self.add_item(edit)
        self.add_item(remove)

    def _make_add_callback(self, event_type: str, hosted: str):
        async def _callback(interaction: discord.Interaction):
            if not _can_edit_calendar(interaction):
                await _deny_calendar_edit(interaction)
                return
            await interaction.response.send_modal(AddEventModal(event_type, hosted))
        return _callback

    async def _edit(self, interaction: discord.Interaction):
        if not _can_edit_calendar(interaction):
            await _deny_calendar_edit(interaction)
            return
        events = await db.get_events(interaction.guild_id)
        if not events:
            await interaction.response.send_message(
                "❌ 編集できるイベントがありません。", ephemeral=True
            )
            return
        view = EditEventSelectView(events, interaction.guild_id)
        await interaction.response.send_message(
            "✏️ 編集するイベントを選択してください：", view=view, ephemeral=True
        )

    async def _remove(self, interaction: discord.Interaction):
        if not _can_edit_calendar(interaction):
            await _deny_calendar_edit(interaction)
            return
        events = await db.get_events(interaction.guild_id)
        if not events:
            await interaction.response.send_message(
                "❌ 削除できるイベントがありません。", ephemeral=True
            )
            return
        view = RemoveEventSelectView(events, interaction.guild_id)
        await interaction.response.send_message(
            "🗑️ 削除するイベントを選択してください：", view=view, ephemeral=True
        )


class CalendarCog(commands.Cog):
    calendar_group = app_commands.Group(name="calendar", description="大会カレンダーのイベントを追加・編集・削除します", guild_only=True)
    admin_calendar = admin_subgroup("calendar", "大会カレンダーの設置（管理者用）")

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_unload(self):
        detach_admin_subgroups(self)

    async def cog_load(self):
        attach_admin_subgroups(self)
        self.bot.add_view(CalendarManagePanelView())

    @commands.Cog.listener()
    async def on_ready(self):
        records = await db.get_all_calendar_messages()
        for r in records:
            view = CalendarView(
                year=r["display_year"],
                month=r["display_month"],
                guild_id=r["guild_id"],
            )
            self.bot.add_view(view)

    async def _refresh_calendar(self, guild_id: int):
        record = await db.get_calendar_message(guild_id)
        if not record:
            return
        ch = self.bot.get_channel(record["channel_id"])
        if not ch:
            return
        try:
            msg = await ch.fetch_message(int(record["message_id"]))
        except Exception as e:
            logger.warning(f"カレンダーメッセージの取得に失敗しました (guild_id={guild_id}): {e}")
            return
        events = await get_calendar_events(guild_id, record["display_year"], record["display_month"])
        embed = build_calendar_embed(record["display_year"], record["display_month"], events)
        view = CalendarView(record["display_year"], record["display_month"], guild_id)
        await msg.edit(embed=embed, view=view)

    @admin_calendar.command(name="setup", description="カレンダーをチャンネルに設置します（管理者のみ）")
    @app_commands.describe(channel="設置するチャンネル（省略時は現在のチャンネル）")
    async def calendar_setup(
        self,
        interaction: discord.Interaction,
        channel: Optional[discord.TextChannel] = None,
    ):
        target = channel or interaction.channel
        now = datetime.datetime.now(JST)
        events = await get_calendar_events(interaction.guild_id, now.year, now.month)
        embed = build_calendar_embed(now.year, now.month, events)
        view = CalendarView(now.year, now.month, interaction.guild_id)

        await interaction.response.defer(ephemeral=True)
        msg = await target.send(embed=embed, view=view)
        self.bot.add_view(view)

        await db.set_calendar_message(
            guild_id=interaction.guild_id,
            channel_id=target.id,
            message_id=str(msg.id),
            year=now.year,
            month=now.month,
        )
        await interaction.followup.send(
            f"✅ カレンダーを {target.mention} に設置しました！", ephemeral=True
        )

    @admin_calendar.command(name="panel", description="イベント追加・削除パネルをこのチャンネルに設置します（管理者用）")
    async def setup_event_panel(self, interaction: discord.Interaction):
        embed = discord.Embed(
            title="📅 イベント管理",
            description=(
                "🟢 **オン大会** / 🔴 **オフ大会** ×「コソ練主催」「外部」のボタンから選択\n"
                "　→ 日付・大会名・時間・場所・URLを入力してカレンダーに追加\n"
                "　（外部イベントはカレンダー上に 🌐 マークが付きます）\n\n"
                "✏️ **イベントを編集**\n"
                "　→ 登録済みイベントの一覧から選択して、日付・大会名・時間・場所・URLを修正\n\n"
                "🗑️ **イベントを削除**\n"
                "　→ 登録済みイベントの一覧から選択して削除"
            ),
            color=discord.Color.from_rgb(52, 152, 219),
        )
        view = CalendarManagePanelView()
        await interaction.response.send_message(embed=embed, view=view)

    @calendar_group.command(name="add", description="カレンダーにイベントを追加します")
    @app_commands.describe(
        date="日付（例: 2026-06-15 または 2026/06/15）",
        name="大会名",
        type="種別",
        hosted="主催（省略時はコソ練主催）",
        time="開始時間（例: 14:00）省略可",
        location="場所 省略可",
        url="詳細URL 省略可",
    )
    @app_commands.choices(type=[
        app_commands.Choice(name="オン大会 🟢", value="online"),
        app_commands.Choice(name="オフ大会 🔴", value="offline"),
    ])
    @app_commands.choices(hosted=[
        app_commands.Choice(name="コソ練主催", value="internal"),
        app_commands.Choice(name="外部イベント 🌐", value="external"),
    ])
    async def add_event(
        self,
        interaction: discord.Interaction,
        date: str,
        name: str,
        type: str,
        hosted: Optional[str] = "internal",
        time: Optional[str] = None,
        location: Optional[str] = None,
        url: Optional[str] = None,
    ):
        if not _can_edit_calendar(interaction):
            await _deny_calendar_edit(interaction)
            return

        parsed_date = None
        for fmt in ("%Y-%m-%d", "%Y/%m/%d"):
            try:
                parsed_date = datetime.datetime.strptime(date, fmt)
                break
            except ValueError:
                continue
        if not parsed_date:
            await interaction.response.send_message(
                "❌ 日付の形式が正しくありません。`YYYY-MM-DD` の形式で入力してください。", ephemeral=True
            )
            return

        if time:
            try:
                datetime.datetime.strptime(time, "%H:%M")
            except ValueError:
                await interaction.response.send_message(
                    "❌ 時間の形式が正しくありません。`HH:MM` の形式で入力してください。", ephemeral=True
                )
                return

        date_str = parsed_date.strftime("%Y-%m-%d")
        await db.add_event(
            guild_id=interaction.guild_id,
            date=date_str,
            name=name,
            type=type,
            time=time,
            location=location,
            url=url,
            hosted=hosted or "internal",
        )
        await self._refresh_calendar(interaction.guild_id)
        hosted_label = "外部イベント" if hosted == "external" else "コソ練主催"
        await interaction.response.send_message(
            f"✅ **{date_str} {name}**（{hosted_label}）を追加しました。", ephemeral=True
        )

    async def _event_choices(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[int]]:
        events = await db.get_events(interaction.guild_id)
        choices = []
        for e in events:
            hosted_tag = "" if e.get("hosted", "internal") == "internal" else "[外部] "
            label = f"{hosted_tag}{e['date']} {e['name']}"
            if current.lower() in label.lower():
                choices.append(app_commands.Choice(name=label[:100], value=e["event_id"]))
        return choices[:25]

    @calendar_group.command(name="edit", description="カレンダーのイベントを編集します（指定した項目だけ変更）")
    @app_commands.describe(
        event_id="編集するイベント（一覧から選択）",
        date="日付（例: 2026-06-15 または 2026/06/15）省略可",
        name="大会名 省略可",
        type="種別 省略可",
        hosted="主催 省略可",
        time="開始時間（例: 14:00）省略可",
        location="場所 省略可",
        url="詳細URL 省略可",
    )
    @app_commands.choices(type=[
        app_commands.Choice(name="オン大会 🟢", value="online"),
        app_commands.Choice(name="オフ大会 🔴", value="offline"),
    ])
    @app_commands.choices(hosted=[
        app_commands.Choice(name="コソ練主催", value="internal"),
        app_commands.Choice(name="外部イベント 🌐", value="external"),
    ])
    async def edit_event(
        self,
        interaction: discord.Interaction,
        event_id: int,
        date: Optional[str] = None,
        name: Optional[str] = None,
        type: Optional[str] = None,
        hosted: Optional[str] = None,
        time: Optional[str] = None,
        location: Optional[str] = None,
        url: Optional[str] = None,
    ):
        if not _can_edit_calendar(interaction):
            await _deny_calendar_edit(interaction)
            return

        fields: dict = {}
        if date is not None:
            parsed_date = None
            for fmt in ("%Y-%m-%d", "%Y/%m/%d"):
                try:
                    parsed_date = datetime.datetime.strptime(date, fmt)
                    break
                except ValueError:
                    continue
            if not parsed_date:
                await interaction.response.send_message(
                    "❌ 日付の形式が正しくありません。`YYYY-MM-DD` の形式で入力してください。", ephemeral=True
                )
                return
            fields["date"] = parsed_date.strftime("%Y-%m-%d")
        if time is not None:
            try:
                datetime.datetime.strptime(time, "%H:%M")
            except ValueError:
                await interaction.response.send_message(
                    "❌ 時間の形式が正しくありません。`HH:MM` の形式で入力してください。", ephemeral=True
                )
                return
            fields["time"] = time
        if name is not None:
            fields["name"] = name
        if type is not None:
            fields["type"] = type
        if hosted is not None:
            fields["hosted"] = hosted
        if location is not None:
            fields["location"] = location
        if url is not None:
            fields["url"] = url

        if not fields:
            await interaction.response.send_message(
                "❌ 変更する項目を1つ以上指定してください。", ephemeral=True
            )
            return

        success = await db.update_event(event_id, interaction.guild_id, fields)
        if not success:
            await interaction.response.send_message(
                "❌ 指定されたイベントが見つかりません。", ephemeral=True
            )
            return
        await self._refresh_calendar(interaction.guild_id)
        await interaction.response.send_message("✅ イベントを更新しました。", ephemeral=True)

    @edit_event.autocomplete("event_id")
    async def edit_event_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[int]]:
        return await self._event_choices(interaction, current)

    @calendar_group.command(name="remove", description="カレンダーからイベントを削除します")
    @app_commands.describe(event_id="削除するイベント（一覧から選択）")
    async def remove_event(self, interaction: discord.Interaction, event_id: int):
        if not _can_edit_calendar(interaction):
            await _deny_calendar_edit(interaction)
            return
        success = await db.delete_event(event_id, interaction.guild_id)
        if not success:
            await interaction.response.send_message(
                "❌ 指定されたイベントが見つかりません。", ephemeral=True
            )
            return
        await self._refresh_calendar(interaction.guild_id)
        await interaction.response.send_message("✅ イベントを削除しました。", ephemeral=True)

    @remove_event.autocomplete("event_id")
    async def remove_event_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[int]]:
        return await self._event_choices(interaction, current)
        return choices[:25]


async def setup(bot: commands.Bot):
    await bot.add_cog(CalendarCog(bot))
