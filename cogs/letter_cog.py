import logging
import discord
from discord import app_commands
from discord.ext import commands
from admin_group import admin_subgroup, attach_admin_subgroups, detach_admin_subgroups

import config
from database.db_manager import (
    add_letter,
    get_letter,
    hide_letter,
    set_letter_admin_message,
    unhide_letter,
)

logger = logging.getLogger("TensokuMatchBot")

# tegami_reply の既定の投稿先チャンネル（channel オプション未指定時に使用）
DEFAULT_REPLY_CHANNEL_ID = 1526810415852687420


def _build_letter_embed(
    letter_id: int, title: str, body: str, is_anonymous: bool, sender_display: str | None = None
) -> discord.Embed:
    embed = discord.Embed(
        title=f"📨 お便り No.{letter_id}",
        color=discord.Color.from_rgb(149, 117, 205),
    )
    embed.add_field(name="件名", value=title, inline=False)
    embed.add_field(name="内容", value=body, inline=False)
    if is_anonymous:
        embed.set_footer(text="送信者：匿名　　/admin tegami check で送信者を確認できます")
    else:
        embed.set_footer(text=f"送信者：{sender_display or '不明'}")
    return embed


def _quote(text: str) -> str:
    """引用表記にする。行頭の「> 」の分だけ長くなるので、Embedフィールドの上限(1024字)に収める"""
    quoted = "\n".join(f"> {line}" for line in text.splitlines())
    return quoted if len(quoted) <= 1024 else quoted[:1023] + "…"


def _build_hidden_embed(letter_id: int) -> discord.Embed:
    embed = discord.Embed(
        title=f"📨 お便り No.{letter_id}",
        description="🚫 このお便りは管理者により非表示にされました。",
        color=discord.Color.from_rgb(100, 100, 100),
    )
    embed.set_footer(text="内容は /admin tegami check で確認できます")
    return embed


class LetterModal(discord.ui.Modal, title="📨 お便りを送る"):
    letter_title = discord.ui.TextInput(
        label="タイトル",
        placeholder="件名を入力してください",
        max_length=100,
        required=True,
    )
    letter_body = discord.ui.TextInput(
        label="本文",
        placeholder="内容を自由に書いてください",
        style=discord.TextStyle.paragraph,
        max_length=1000,
        required=True,
    )

    def __init__(self, anonymous: bool = True):
        super().__init__()
        self.anonymous = anonymous
        if anonymous:
            self.letter_body.placeholder = "内容を自由に書いてください（誰が送ったかは表示されません）"
        else:
            self.letter_body.placeholder = "内容を自由に書いてください（あなたの名前が表示されます）"

    async def on_submit(self, interaction: discord.Interaction):
        admin_channel_id = config.LETTER_ADMIN_CHANNEL_ID
        if not admin_channel_id:
            await interaction.response.send_message(
                "❌ 送信先チャンネルが設定されていません。管理者にお知らせください。",
                ephemeral=True,
            )
            return

        admin_channel = interaction.client.get_channel(admin_channel_id)
        if admin_channel is None:
            await interaction.response.send_message(
                "❌ 送信先チャンネルが見つかりません。管理者にお知らせください。",
                ephemeral=True,
            )
            return

        letter_id = await add_letter(
            sender_id=interaction.user.id,
            title=self.letter_title.value,
            body=self.letter_body.value,
            is_anonymous=self.anonymous,
        )

        sender_display = None if self.anonymous else interaction.user.display_name
        embed = _build_letter_embed(
            letter_id, self.letter_title.value, self.letter_body.value, self.anonymous, sender_display
        )

        message = await admin_channel.send(embed=embed)
        await set_letter_admin_message(letter_id, message.id)
        logger.info(
            f"お便り投稿 letter_id={letter_id} sender={interaction.user.id} anonymous={self.anonymous}"
        )

        confirm_text = "✅ お便りを匿名で送信しました！" if self.anonymous else "✅ お便りを名前付きで送信しました！"
        await interaction.response.send_message(confirm_text, ephemeral=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        logger.error(f"LetterModal エラー: {error}")
        await interaction.response.send_message(
            "❌ 送信中にエラーが発生しました。しばらくしてから再試行してください。",
            ephemeral=True,
        )


class ReplyModal(discord.ui.Modal, title="💬 お便りに返信する"):
    reply_body = discord.ui.TextInput(
        label="返信内容",
        placeholder="返信の本文を書いてください",
        style=discord.TextStyle.paragraph,
        max_length=1000,
        required=True,
    )

    def __init__(self, letter_id: int, letter, show_quote: bool, target_channel: discord.TextChannel):
        super().__init__()
        self.letter_id = letter_id
        self.letter = letter
        self.show_quote = show_quote
        self.target_channel = target_channel

    async def on_submit(self, interaction: discord.Interaction):
        embed = discord.Embed(
            title=f"💬 お便り No.{self.letter_id} への返信",
            color=discord.Color.from_rgb(88, 101, 242),
        )
        if self.show_quote:
            quoted_title = _quote(self.letter["title"])
            quoted_body = _quote(self.letter["body"])
            embed.add_field(name="引用（件名）", value=quoted_title, inline=False)
            embed.add_field(name="引用（内容）", value=quoted_body, inline=False)
        elif self.letter["is_hidden"]:
            embed.description = "（このお便りは非表示のため、内容は伏せています）"
        embed.add_field(name="返信", value=self.reply_body.value, inline=False)
        embed.set_footer(text=f"返信者：{interaction.user.display_name}")

        await self.target_channel.send(embed=embed)
        await interaction.response.send_message(
            f"✅ {self.target_channel.mention} に返信を投稿しました。",
            ephemeral=True,
        )
        logger.info(
            f"tegami_reply: admin={interaction.user.id} letter_id={self.letter_id} "
            f"quoted={self.show_quote} channel={self.target_channel.id}"
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        logger.error(f"ReplyModal エラー: {error}")
        await interaction.response.send_message(
            "❌ 返信の投稿中にエラーが発生しました。しばらくしてから再試行してください。",
            ephemeral=True,
        )


class ReplyEditModal(discord.ui.Modal, title="💬 返信内容を編集"):
    def __init__(self, message: discord.Message, embed: discord.Embed, field_index: int):
        super().__init__()
        self.message = message
        self.embed = embed
        self.field_index = field_index
        current_text = embed.fields[field_index].value
        self.reply_body = discord.ui.TextInput(
            label="返信内容",
            style=discord.TextStyle.paragraph,
            max_length=1000,
            required=True,
            default=current_text,
        )
        self.add_item(self.reply_body)

    async def on_submit(self, interaction: discord.Interaction):
        field = self.embed.fields[self.field_index]
        self.embed.set_field_at(
            self.field_index, name=field.name, value=self.reply_body.value, inline=field.inline
        )
        await self.message.edit(embed=self.embed)
        await interaction.response.send_message("✅ 返信内容を編集しました。", ephemeral=True)
        logger.info(
            f"tegami_reply_edit: admin={interaction.user.id} message_id={self.message.id}"
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        logger.error(f"ReplyEditModal エラー: {error}")
        await interaction.response.send_message(
            "❌ 編集中にエラーが発生しました。しばらくしてから再試行してください。",
            ephemeral=True,
        )


async def _reject_outside_guild(interaction: discord.Interaction) -> bool:
    """管理者用コマンドがDMから実行された場合に拒否する（default_permissions はDMでは効かないため）"""
    if interaction.guild is not None:
        return False
    await interaction.response.send_message(
        "❌ このコマンドはサーバー内で実行してください。", ephemeral=True
    )
    return True


async def _reject_non_admin(interaction: discord.Interaction) -> bool:
    """/admin tegami の送信者確認・返信・非表示はサーバー管理者（administrator）だけに許す。

    /admin グループの既定権限は「サーバー管理」なので、それより強い権限はここで確かめる。
    """
    if await _reject_outside_guild(interaction):
        return True
    perms = getattr(interaction.user, "guild_permissions", None)
    if perms is not None and perms.administrator:
        return False
    await interaction.response.send_message(
        "❌ このコマンドはサーバー管理者のみ実行できます。", ephemeral=True
    )
    return True


@app_commands.context_menu(name="お便り返信を編集")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def edit_letter_reply(interaction: discord.Interaction, message: discord.Message):
    if await _reject_outside_guild(interaction):
        return
    if message.author.id != interaction.client.user.id or not message.embeds:
        await interaction.response.send_message(
            "❌ このメッセージはBotが投稿したお便り返信ではありません。",
            ephemeral=True,
        )
        return

    embed = message.embeds[0]
    if not embed.title or "への返信" not in embed.title:
        await interaction.response.send_message(
            "❌ このメッセージはお便り返信ではありません。",
            ephemeral=True,
        )
        return

    field_index = next((i for i, f in enumerate(embed.fields) if f.name == "返信"), None)
    if field_index is None:
        await interaction.response.send_message(
            "❌ このメッセージに返信内容が見つかりませんでした。",
            ephemeral=True,
        )
        return

    await interaction.response.send_modal(ReplyEditModal(message, embed, field_index))


class LetterPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

        anonymous_btn = discord.ui.Button(
            label="📨 匿名で送る",
            style=discord.ButtonStyle.primary,
            custom_id="letter_panel_anonymous",
        )
        anonymous_btn.callback = self._anonymous_callback
        self.add_item(anonymous_btn)

        named_btn = discord.ui.Button(
            label="🙋 名前を出して送る",
            style=discord.ButtonStyle.secondary,
            custom_id="letter_panel_named",
        )
        named_btn.callback = self._named_callback
        self.add_item(named_btn)

    async def _anonymous_callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(LetterModal(anonymous=True))

    async def _named_callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(LetterModal(anonymous=False))


class LetterCog(commands.Cog):
    admin_tegami = admin_subgroup("tegami", "お便りの管理（管理者用）")

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_load(self):
        attach_admin_subgroups(self)
        self.bot.add_view(LetterPanelView())
        self.bot.tree.add_command(edit_letter_reply)

    async def cog_unload(self):
        detach_admin_subgroups(self)
        self.bot.tree.remove_command(
            edit_letter_reply.name, type=discord.AppCommandType.message
        )

    @app_commands.command(name="tegami", description="お便りを送ります（匿名/名前表示を選べます）")
    @app_commands.describe(anonymous="匿名で送信するか（既定：匿名）")
    async def tegami(self, interaction: discord.Interaction, anonymous: bool = True):
        await interaction.response.send_modal(LetterModal(anonymous=anonymous))

    @admin_tegami.command(name="panel", description="お便りボタンをこのチャンネルに設置します（管理者用）")
    async def setup_letter_panel(self, interaction: discord.Interaction):
        embed = discord.Embed(
            title="📨 お便り",
            description=(
                "下のボタンを押すとお便り送信フォームが開きます。\n"
                "「📨 匿名で送る」を選ぶと送信者名は **表示されません**（匿名）。\n"
                "「🙋 名前を出して送る」を選ぶとあなたの名前が表示された状態で届きます。"
            ),
            color=discord.Color.from_rgb(149, 117, 205),
        )
        view = LetterPanelView()
        await interaction.response.send_message(embed=embed, view=view)
        logger.info(f"setup_letter_panel: channel={interaction.channel_id} by user={interaction.user.id}")

    @admin_tegami.command(name="check", description="【管理者専用】お便りの送信者を確認します")
    @app_commands.describe(letter_id="確認したいお便りのNo.")
    async def tegami_check(self, interaction: discord.Interaction, letter_id: int):
        if await _reject_non_admin(interaction):
            return
        letter = await get_letter(letter_id)
        if letter is None:
            await interaction.response.send_message(
                f"❌ No.{letter_id} のお便りは見つかりませんでした。",
                ephemeral=True,
            )
            return

        sender = interaction.guild.get_member(letter["sender_id"])
        if sender:
            sender_info = f"{sender.display_name}（{sender}）ID: `{sender.id}`"
        else:
            sender_info = f"ID: `{letter['sender_id']}`（サーバーに存在しないユーザー）"

        embed = discord.Embed(
            title=f"📋 お便り No.{letter_id} の送信者情報",
            color=discord.Color.from_rgb(231, 76, 60),
        )
        embed.add_field(name="送信者", value=sender_info, inline=False)
        embed.add_field(name="タイトル", value=letter["title"], inline=False)
        embed.add_field(name="本文", value=letter["body"], inline=False)
        embed.add_field(name="送信日時", value=letter["created_at"], inline=False)
        embed.set_footer(text="この情報は管理者のみに表示されています")

        await interaction.response.send_message(embed=embed, ephemeral=True)

        # 管理用チャンネルにも記録を残す
        admin_channel_id = config.LETTER_ADMIN_CHANNEL_ID
        if admin_channel_id:
            admin_channel = interaction.client.get_channel(admin_channel_id)
            if admin_channel:
                log_embed = discord.Embed(
                    title=f"📋 お便り No.{letter_id} 確認ログ",
                    color=discord.Color.from_rgb(231, 76, 60),
                )
                # 匿名性を保つため、ログには「誰が確認したか」だけを残し、送信者は載せない
                log_embed.add_field(name="確認した管理者", value=f"{interaction.user.display_name}（{interaction.user}）", inline=False)
                await admin_channel.send(embed=log_embed)

        logger.info(
            f"tegami_check: admin={interaction.user.id} letter_id={letter_id} sender={letter['sender_id']}"
        )

    @admin_tegami.command(name="reply", description="【管理者専用】お便りに返信を投稿します")
    @app_commands.describe(
        letter_id="返信したいお便りのNo.",
        quote="元のお便りの内容を引用するか（既定：引用する）",
        channel="返信を投稿するチャンネル（未指定の場合は既定のお便り返信チャンネル）",
    )
    async def tegami_reply(
        self,
        interaction: discord.Interaction,
        letter_id: int,
        quote: bool = True,
        channel: discord.TextChannel = None,
    ):
        if await _reject_non_admin(interaction):
            return
        letter = await get_letter(letter_id)
        if letter is None:
            await interaction.response.send_message(
                f"❌ No.{letter_id} のお便りは見つかりませんでした。",
                ephemeral=True,
            )
            return

        target_channel = channel or interaction.client.get_channel(DEFAULT_REPLY_CHANNEL_ID)
        if target_channel is None:
            await interaction.response.send_message(
                "❌ 返信先チャンネルが見つかりませんでした。channel オプションで指定してください。",
                ephemeral=True,
            )
            return

        # 非表示にしたお便りは、たとえ引用を指定されても内容を出さない
        show_quote = quote and not letter["is_hidden"]

        await interaction.response.send_modal(
            ReplyModal(letter_id, letter, show_quote, target_channel)
        )

    @admin_tegami.command(name="hide", description="【管理者専用】不適切なお便りを非表示にします")
    @app_commands.describe(letter_id="非表示にしたいお便りのNo.")
    async def tegami_hide(self, interaction: discord.Interaction, letter_id: int):
        if await _reject_non_admin(interaction):
            return
        letter = await get_letter(letter_id)
        if letter is None:
            await interaction.response.send_message(
                f"❌ No.{letter_id} のお便りは見つかりませんでした。",
                ephemeral=True,
            )
            return

        if letter["is_hidden"]:
            await interaction.response.send_message(
                f"⚠️ No.{letter_id} のお便りは既に非表示になっています。",
                ephemeral=True,
            )
            return

        await hide_letter(letter_id)

        await self._sync_admin_message(interaction, letter_id, letter["admin_message_id"], hidden=True)

        await interaction.response.send_message(
            f"✅ お便り No.{letter_id} を非表示にしました。",
            ephemeral=True,
        )
        logger.info(f"tegami_hide: admin={interaction.user.id} letter_id={letter_id}")

    @admin_tegami.command(name="unhide", description="【管理者専用】非表示にしたお便りを再表示します")
    @app_commands.describe(letter_id="再表示したいお便りのNo.")
    async def tegami_unhide(self, interaction: discord.Interaction, letter_id: int):
        if await _reject_non_admin(interaction):
            return
        letter = await get_letter(letter_id)
        if letter is None:
            await interaction.response.send_message(
                f"❌ No.{letter_id} のお便りは見つかりませんでした。",
                ephemeral=True,
            )
            return

        if not letter["is_hidden"]:
            await interaction.response.send_message(
                f"⚠️ No.{letter_id} のお便りは非表示になっていません。",
                ephemeral=True,
            )
            return

        await unhide_letter(letter_id)

        await self._sync_admin_message(interaction, letter_id, letter["admin_message_id"], hidden=False, letter=letter)

        await interaction.response.send_message(
            f"✅ お便り No.{letter_id} を再表示しました。",
            ephemeral=True,
        )
        logger.info(f"tegami_unhide: admin={interaction.user.id} letter_id={letter_id}")

    async def _sync_admin_message(self, interaction, letter_id, admin_message_id, hidden, letter=None):
        """管理チャンネルに投稿済みのお便りEmbedを非表示/再表示状態に合わせて編集する"""
        admin_channel_id = config.LETTER_ADMIN_CHANNEL_ID
        if not admin_channel_id or not admin_message_id:
            return

        admin_channel = interaction.client.get_channel(admin_channel_id)
        if admin_channel is None:
            return

        try:
            message = await admin_channel.fetch_message(admin_message_id)
        except discord.NotFound:
            return

        if hidden:
            embed = _build_hidden_embed(letter_id)
        else:
            is_anonymous = bool(letter["is_anonymous"])
            sender_display = None
            if not is_anonymous:
                member = interaction.guild.get_member(letter["sender_id"])
                sender_display = member.display_name if member else f"ID:{letter['sender_id']}"
            embed = _build_letter_embed(
                letter_id, letter["title"], letter["body"], is_anonymous, sender_display
            )

        await message.edit(embed=embed)


async def setup(bot: commands.Bot):
    await bot.add_cog(LetterCog(bot))
