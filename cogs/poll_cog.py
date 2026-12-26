import datetime
import io
import json
import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks
from admin_group import admin_subgroup, attach_admin_subgroups, detach_admin_subgroups

import database.db_manager as db

logger = logging.getLogger("TensokuMatchBot")

JST = datetime.timezone(datetime.timedelta(hours=9))


def _is_manager(interaction: discord.Interaction) -> bool:
    """サーバー管理権限を持つか（DMなどサーバー外では常にFalse）"""
    return isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.manage_guild


async def _reject_if_cannot_post(interaction: discord.Interaction, channel) -> bool:
    """channel オプションで別チャンネルを指定されたとき、本人が書き込めないチャンネルへBot経由で投稿させない"""
    if channel is None or channel.id == interaction.channel_id:
        return False
    perms = channel.permissions_for(interaction.user)
    if perms.view_channel and perms.send_messages:
        return False
    await interaction.response.send_message(
        f"❌ {channel.mention} に投稿する権限がありません。", ephemeral=True
    )
    return True


# ──────────────────────────────────────────────────────────────
# Embed ビルダー
# ──────────────────────────────────────────────────────────────

def build_poll_embed(
    question: str,
    options: list[str],
    vote_rows: list,
    is_active: bool = True,
    creator_name: str = "",
    allow_multiple: bool = True,
    deadline: str | None = None,
    voter_names_per_option: list[list[str]] | None = None,
) -> discord.Embed:
    """ボタン投票アンケートの結果Embedを構築する"""
    option_counts = [0] * len(options)
    voter_ids: set[int] = set()
    for row in vote_rows:
        option_counts[row["option_index"]] += 1
        voter_ids.add(row["user_id"])

    total_participants = len(voter_ids)
    lines = []
    for i, option in enumerate(options):
        count = option_counts[i]
        if total_participants > 0:
            pct = count / total_participants * 100
            filled = round(pct / 100 * 15)
            bar = "█" * filled + "░" * (15 - filled)
            pct_str = f"{pct:.1f}%"
        else:
            bar = "░" * 15
            pct_str = "0.0%"
        line = f"**{i + 1}. {option}**\n`{bar}` {count}票 ({pct_str})"
        if voter_names_per_option and voter_names_per_option[i]:
            line += "\n└ " + "、".join(voter_names_per_option[i])
        lines.append(line)

    description = "\n\n".join(lines) if lines else "選択肢がありません。"
    if len(description) > 4096:
        description = description[:4095] + "…"
    color = discord.Color.blue() if is_active else discord.Color.from_rgb(120, 120, 120)
    status = "🟢 投票受付中" if is_active else "🔴 終了"
    select_mode = "複数選択可" if allow_multiple else "単一選択"

    footer_parts = [status, select_mode, f"参加者: {total_participants}人"]
    if deadline:
        footer_parts.append(f"期限: {deadline}")

    embed = discord.Embed(title=f"📊 {question}", description=description, color=color)
    embed.set_footer(text=" | ".join(footer_parts))
    if creator_name:
        embed.set_author(name=f"作成: {creator_name}")
    return embed


def build_survey_embed(
    title: str,
    questions: list[str],
    response_count: int,
    is_active: bool = True,
    creator_name: str = "",
) -> discord.Embed:
    """テキスト回答式アンケートのEmbedを構築する"""
    color = discord.Color.green() if is_active else discord.Color.from_rgb(120, 120, 120)
    status = "🟢 回答受付中" if is_active else "🔴 終了"

    lines = [f"**Q{i + 1}. {q}**" for i, q in enumerate(questions)]
    description = "\n".join(lines)

    embed = discord.Embed(title=f"📝 {title}", description=description, color=color)
    embed.set_footer(text=f"{status} | 回答数: {response_count}件 | 下のボタンで回答できます")
    if creator_name:
        embed.set_author(name=f"作成: {creator_name}")
    return embed


# ──────────────────────────────────────────────────────────────
# Poll UI
# ──────────────────────────────────────────────────────────────

class PollButton(discord.ui.Button):
    def __init__(self, poll_id: str, option_index: int, label: str):
        super().__init__(
            style=discord.ButtonStyle.primary,
            label=label[:80],
            custom_id=f"poll_vote_{poll_id}_{option_index}",
        )
        self.poll_id = poll_id
        self.option_index = option_index

    async def callback(self, interaction: discord.Interaction):
        poll = await db.get_poll(self.poll_id)
        if not poll or not poll["is_active"]:
            await interaction.response.send_message(
                "⚠️ このアンケートはすでに終了しています。", ephemeral=True
            )
            return

        # 期限チェック
        deadline = poll["deadline"]
        if deadline:
            now_str = datetime.datetime.now(JST).strftime("%Y-%m-%d %H:%M")
            if now_str >= deadline:
                # 締め切り処理（表示更新・結果発表）は定期タスクに任せる
                await interaction.response.send_message(
                    "⚠️ このアンケートの期限が過ぎています。", ephemeral=True
                )
                return

        allow_multiple = bool(poll["allow_multiple"])
        options = json.loads(poll["options"])

        if allow_multiple:
            toggled = await db.toggle_poll_vote(self.poll_id, interaction.user.id, self.option_index)
        else:
            toggled = await db.set_single_poll_vote(self.poll_id, interaction.user.id, self.option_index)

        vote_rows = await db.get_poll_votes(self.poll_id)
        is_anonymous = bool(poll["is_anonymous"]) if "is_anonymous" in poll.keys() else True
        voter_names = None if is_anonymous else build_voter_names(vote_rows, options, interaction.client)
        embed = build_poll_embed(
            question=poll["question"],
            options=options,
            vote_rows=vote_rows,
            is_active=True,
            allow_multiple=allow_multiple,
            deadline=deadline,
            voter_names_per_option=voter_names,
        )
        await interaction.response.edit_message(embed=embed, view=self.view)

        action = (
            f"✅ 「{options[self.option_index]}」に投票しました！"
            if toggled
            else f"↩️ 「{options[self.option_index]}」の投票を取り消しました。"
        )
        await interaction.followup.send(action, ephemeral=True)


class PollCancelButton(discord.ui.Button):
    def __init__(self, poll_id: str):
        super().__init__(
            style=discord.ButtonStyle.secondary,
            label="投票を取り消す",
            emoji="🗑️",
            custom_id=f"poll_cancel_{poll_id}",
            row=4,
        )
        self.poll_id = poll_id

    async def callback(self, interaction: discord.Interaction):
        poll = await db.get_poll(self.poll_id)
        if not poll or not poll["is_active"]:
            await interaction.response.send_message(
                "⚠️ このアンケートはすでに終了しています。", ephemeral=True
            )
            return

        # 期限チェック
        deadline = poll["deadline"]
        if deadline:
            now_str = datetime.datetime.now(JST).strftime("%Y-%m-%d %H:%M")
            if now_str >= deadline:
                # 締め切り処理（表示更新・結果発表）は定期タスクに任せる
                await interaction.response.send_message(
                    "⚠️ このアンケートの期限が過ぎています。", ephemeral=True
                )
                return

        removed = await db.clear_poll_votes(self.poll_id, interaction.user.id)
        if removed == 0:
            await interaction.response.send_message(
                "ℹ️ まだこのアンケートに投票していません。", ephemeral=True
            )
            return

        options = json.loads(poll["options"])
        vote_rows = await db.get_poll_votes(self.poll_id)
        is_anonymous = bool(poll["is_anonymous"]) if "is_anonymous" in poll.keys() else True
        voter_names = None if is_anonymous else build_voter_names(vote_rows, options, interaction.client)
        embed = build_poll_embed(
            question=poll["question"],
            options=options,
            vote_rows=vote_rows,
            is_active=True,
            allow_multiple=bool(poll["allow_multiple"]),
            deadline=deadline,
            voter_names_per_option=voter_names,
        )
        await interaction.response.edit_message(embed=embed, view=self.view)
        await interaction.followup.send("↩️ 投票をすべて取り消しました。", ephemeral=True)


class PollView(discord.ui.View):
    def __init__(self, poll_id: str, options: list[str]):
        super().__init__(timeout=None)
        for i, option in enumerate(options):
            self.add_item(PollButton(poll_id=poll_id, option_index=i, label=option))
        self.add_item(PollCancelButton(poll_id=poll_id))


# ──────────────────────────────────────────────────────────────
# Survey UI
# ──────────────────────────────────────────────────────────────

class SurveyAnswerModal(discord.ui.Modal):
    def __init__(self, survey_id: str, title: str, questions: list[str]):
        super().__init__(title=title[:45])
        self.survey_id = survey_id
        for i, q in enumerate(questions[:4]):
            self.add_item(
                discord.ui.TextInput(
                    label=q[:45],
                    placeholder="回答を入力してください...",
                    required=True,
                    max_length=500,
                    style=discord.TextStyle.paragraph,
                    row=i,
                )
            )

    async def on_submit(self, interaction: discord.Interaction):
        # フォームを開いている間に締め切られた・別のフォームから回答済みになった場合は受け付けない
        survey = await db.get_survey(self.survey_id)
        if not survey or not survey["is_active"]:
            await interaction.response.send_message(
                "⚠️ このアンケートはすでに終了しています。", ephemeral=True
            )
            return
        if await db.has_survey_responded(self.survey_id, interaction.user.id):
            await interaction.response.send_message("⚠️ すでに回答済みです。", ephemeral=True)
            return

        answers = [item.value for item in self.children]
        await db.add_survey_response(
            survey_id=self.survey_id,
            user_id=interaction.user.id,
            answers=answers,
        )
        await interaction.response.send_message(
            "✅ 回答を送信しました！ありがとうございます。", ephemeral=True
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await interaction.response.send_message(
            f"⚠️ エラーが発生しました: {error}", ephemeral=True
        )


class SurveyAnswerButton(discord.ui.Button):
    def __init__(self, survey_id: str):
        super().__init__(
            style=discord.ButtonStyle.success,
            label="回答する",
            emoji="📝",
            custom_id=f"survey_answer_{survey_id}",
        )
        self.survey_id = survey_id

    async def callback(self, interaction: discord.Interaction):
        survey = await db.get_survey(self.survey_id)
        if not survey or not survey["is_active"]:
            await interaction.response.send_message(
                "⚠️ このアンケートはすでに終了しています。", ephemeral=True
            )
            return

        if await db.has_survey_responded(self.survey_id, interaction.user.id):
            await interaction.response.send_message(
                "⚠️ すでに回答済みです。", ephemeral=True
            )
            return

        questions = json.loads(survey["questions"])
        modal = SurveyAnswerModal(
            survey_id=self.survey_id,
            title=survey["title"],
            questions=questions,
        )
        await interaction.response.send_modal(modal)


class SurveyAnswerView(discord.ui.View):
    def __init__(self, survey_id: str):
        super().__init__(timeout=None)
        self.add_item(SurveyAnswerButton(survey_id=survey_id))


class SurveyCreateModal(discord.ui.Modal, title="アンケートを作成"):
    survey_title_field = discord.ui.TextInput(
        label="アンケートタイトル",
        placeholder="例: 大会スケジュールアンケート2026",
        required=True,
        max_length=100,
    )
    q1 = discord.ui.TextInput(
        label="質問1（必須）",
        placeholder="質問を入力してください",
        required=True,
        max_length=100,
    )
    q2 = discord.ui.TextInput(
        label="質問2（任意）",
        placeholder="質問を入力してください",
        required=False,
        max_length=100,
    )
    q3 = discord.ui.TextInput(
        label="質問3（任意）",
        placeholder="質問を入力してください",
        required=False,
        max_length=100,
    )
    q4 = discord.ui.TextInput(
        label="質問4（任意）",
        placeholder="質問を入力してください",
        required=False,
        max_length=100,
    )

    def __init__(self, target_channel: discord.TextChannel, bot_instance: commands.Bot):
        super().__init__()
        self.target_channel = target_channel
        self.bot_instance = bot_instance

    async def on_submit(self, interaction: discord.Interaction):
        questions = [
            q.value.strip()
            for q in [self.q1, self.q2, self.q3, self.q4]
            if q.value.strip()
        ]
        if not questions:
            await interaction.response.send_message(
                "❌ 質問が入力されていません。", ephemeral=True
            )
            return

        title = self.survey_title_field.value.strip()
        embed = build_survey_embed(
            title=title,
            questions=questions,
            response_count=0,
            is_active=True,
            creator_name=interaction.user.display_name,
        )

        await interaction.response.defer(ephemeral=True)
        msg = await self.target_channel.send(embed=embed)
        survey_id = str(msg.id)

        await db.create_survey(
            survey_id=survey_id,
            channel_id=self.target_channel.id,
            creator_id=interaction.user.id,
            title=title,
            questions=questions,
        )

        view = SurveyAnswerView(survey_id=survey_id)
        self.bot_instance.add_view(view)
        await msg.edit(view=view)

        await interaction.followup.send(
            f"✅ アンケートを {self.target_channel.mention} に作成しました！\n"
            f"メッセージID: `{survey_id}`\n"
            f"結果確認・締め切りに使用するので控えておいてください。",
            ephemeral=True,
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await interaction.response.send_message(
            f"⚠️ エラーが発生しました: {error}", ephemeral=True
        )


class SurveyEditModal(discord.ui.Modal, title="アンケートを編集"):
    def __init__(self, survey_id: str, survey_row, bot_instance: commands.Bot):
        super().__init__()
        self.survey_id = survey_id
        current_questions = json.loads(survey_row["questions"])
        self.old_question_count = len(current_questions)
        self.bot_instance = bot_instance

        padded = current_questions + [""] * (4 - len(current_questions))

        self.survey_title_field = discord.ui.TextInput(
            label="アンケートタイトル",
            default=survey_row["title"],
            required=True,
            max_length=100,
        )
        self.q1 = discord.ui.TextInput(
            label="質問1（必須）", default=padded[0], required=True, max_length=100
        )
        self.q2 = discord.ui.TextInput(
            label="質問2（任意）", default=padded[1], required=False, max_length=100
        )
        self.q3 = discord.ui.TextInput(
            label="質問3（任意）", default=padded[2], required=False, max_length=100
        )
        self.q4 = discord.ui.TextInput(
            label="質問4（任意）", default=padded[3], required=False, max_length=100
        )
        self.add_item(self.survey_title_field)
        self.add_item(self.q1)
        self.add_item(self.q2)
        self.add_item(self.q3)
        self.add_item(self.q4)

    async def on_submit(self, interaction: discord.Interaction):
        questions = [
            q.value.strip() for q in [self.q1, self.q2, self.q3, self.q4] if q.value.strip()
        ]
        if not questions:
            await interaction.response.send_message(
                "❌ 質問が入力されていません。", ephemeral=True
            )
            return

        responses = await db.get_survey_responses(self.survey_id)
        if responses and len(questions) != self.old_question_count:
            await interaction.response.send_message(
                "❌ すでに回答がある状態では質問数を変更できません。\n"
                "（既存の回答と質問がずれてしまうため）質問の文言だけ編集するか、"
                "`/survey close` で締め切って新しく `/survey create` を作成してください。",
                ephemeral=True,
            )
            return

        title = self.survey_title_field.value.strip()
        await db.update_survey(self.survey_id, title, questions)

        survey = await db.get_survey(self.survey_id)
        embed = build_survey_embed(
            title=title,
            questions=questions,
            response_count=len(responses),
            is_active=bool(survey["is_active"]),
        )

        try:
            ch = self.bot_instance.get_channel(survey["channel_id"]) or await self.bot_instance.fetch_channel(
                survey["channel_id"]
            )
            msg = await ch.fetch_message(int(self.survey_id))
            await msg.edit(embed=embed)
        except Exception as e:
            logger.warning(f"アンケートメッセージの更新に失敗しました (survey_id={self.survey_id}): {e}")

        await interaction.response.send_message("✅ アンケートを編集しました。", ephemeral=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await interaction.response.send_message(
            f"⚠️ エラーが発生しました: {error}", ephemeral=True
        )


# ──────────────────────────────────────────────────────────────
# 作成パネル（ボタンからアンケートを作成）
# ──────────────────────────────────────────────────────────────

def _parse_bool(text: str, default: bool = True) -> bool:
    """「はい/いいえ」形式のテキストをboolに変換する"""
    value = text.strip()
    if not value:
        return default
    return value not in ("いいえ", "no", "No", "NO", "0", "false", "False")


class PollCreateModal(discord.ui.Modal, title="投票アンケートを作成"):
    question_field = discord.ui.TextInput(
        label="質問",
        placeholder="例: 次回大会の開催日程は？",
        required=True,
        max_length=200,
    )
    options_field = discord.ui.TextInput(
        label="選択肢（カンマ区切り・1〜10個）",
        placeholder="例: 参加 　※1個だけでも作成できます",
        required=True,
        max_length=300,
    )
    allow_multiple_field = discord.ui.TextInput(
        label="複数選択を許可する？（はい/いいえ）",
        default="はい",
        required=False,
        max_length=10,
    )
    anonymous_field = discord.ui.TextInput(
        label="匿名にする？（はい/いいえ）",
        default="はい",
        required=False,
        max_length=10,
    )
    deadline_field = discord.ui.TextInput(
        label="締め切り（任意・YYYY-MM-DD HH:MM）",
        placeholder="例: 2026-06-30 23:59",
        required=False,
        max_length=20,
    )

    def __init__(self, target_channel: discord.TextChannel, bot_instance: commands.Bot):
        super().__init__()
        self.target_channel = target_channel
        self.bot_instance = bot_instance

    async def on_submit(self, interaction: discord.Interaction):
        question = self.question_field.value.strip()
        option_list = [o.strip() for o in self.options_field.value.split(",") if o.strip()]

        if len(option_list) < 1:
            await interaction.response.send_message(
                "❌ 選択肢を1個以上入力してください。\n例: `参加` または `霊夢,魔理沙,チルノ`",
                ephemeral=True,
            )
            return
        if len(option_list) > 10:
            await interaction.response.send_message(
                "❌ 選択肢は最大10個です。", ephemeral=True
            )
            return

        allow_multiple = _parse_bool(self.allow_multiple_field.value, default=True)
        anonymous = _parse_bool(self.anonymous_field.value, default=True)

        deadline_str: str | None = None
        deadline_input = self.deadline_field.value.strip()
        if deadline_input:
            parsed = None
            for fmt in ("%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M"):
                try:
                    parsed = datetime.datetime.strptime(deadline_input, fmt).replace(tzinfo=JST)
                    break
                except ValueError:
                    continue
            if parsed is None:
                await interaction.response.send_message(
                    "❌ 期限の形式が正しくありません。`YYYY-MM-DD HH:MM` の形式で入力してください。\n例: `2026-06-30 23:59`",
                    ephemeral=True,
                )
                return
            if parsed <= datetime.datetime.now(JST):
                await interaction.response.send_message(
                    "❌ 期限は現在より未来の日時を指定してください。", ephemeral=True
                )
                return
            deadline_str = parsed.strftime("%Y-%m-%d %H:%M")

        embed = build_poll_embed(
            question=question,
            options=option_list,
            vote_rows=[],
            is_active=True,
            creator_name=interaction.user.display_name,
            allow_multiple=allow_multiple,
            deadline=deadline_str,
        )

        await interaction.response.defer(ephemeral=True)
        msg = await self.target_channel.send(embed=embed)
        poll_id = str(msg.id)

        await db.create_poll(
            poll_id=poll_id,
            channel_id=self.target_channel.id,
            creator_id=interaction.user.id,
            question=question,
            options=option_list,
            allow_multiple=allow_multiple,
            is_anonymous=anonymous,
            deadline=deadline_str,
        )

        view = PollView(poll_id=poll_id, options=option_list)
        self.bot_instance.add_view(view)
        await msg.edit(view=view)

        await interaction.followup.send(
            f"✅ 投票アンケートを {self.target_channel.mention} に作成しました！\n"
            f"メッセージID: `{poll_id}`",
            ephemeral=True,
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await interaction.response.send_message(
            f"⚠️ エラーが発生しました: {error}", ephemeral=True
        )


class PollEditModal(discord.ui.Modal, title="投票アンケートを編集"):
    def __init__(self, poll_id: str, poll_row, bot_instance: commands.Bot):
        super().__init__()
        self.poll_id = poll_id
        self.old_options = json.loads(poll_row["options"])
        self.was_anonymous = bool(poll_row["is_anonymous"])
        self.bot_instance = bot_instance

        self.question_field = discord.ui.TextInput(
            label="質問",
            default=poll_row["question"],
            required=True,
            max_length=200,
        )
        self.options_field = discord.ui.TextInput(
            label="選択肢（カンマ区切り・1〜10個）",
            default=", ".join(self.old_options),
            required=True,
            max_length=300,
        )
        self.allow_multiple_field = discord.ui.TextInput(
            label="複数選択を許可する？（はい/いいえ）",
            default="はい" if poll_row["allow_multiple"] else "いいえ",
            required=False,
            max_length=10,
        )
        self.anonymous_field = discord.ui.TextInput(
            label="匿名にする？（はい/いいえ）",
            default="はい" if poll_row["is_anonymous"] else "いいえ",
            required=False,
            max_length=10,
        )
        self.deadline_field = discord.ui.TextInput(
            label="締め切り（任意・YYYY-MM-DD HH:MM）",
            default=poll_row["deadline"] or "",
            required=False,
            max_length=20,
        )
        self.add_item(self.question_field)
        self.add_item(self.options_field)
        self.add_item(self.allow_multiple_field)
        self.add_item(self.anonymous_field)
        self.add_item(self.deadline_field)

    async def on_submit(self, interaction: discord.Interaction):
        question = self.question_field.value.strip()
        option_list = [o.strip() for o in self.options_field.value.split(",") if o.strip()]

        if len(option_list) < 1:
            await interaction.response.send_message(
                "❌ 選択肢を1個以上入力してください。", ephemeral=True
            )
            return
        if len(option_list) > 10:
            await interaction.response.send_message(
                "❌ 選択肢は最大10個です。", ephemeral=True
            )
            return

        vote_rows = await db.get_poll_votes(self.poll_id)
        if vote_rows and len(option_list) != len(self.old_options):
            await interaction.response.send_message(
                "❌ すでに投票がある状態では選択肢の数を変更できません。\n"
                "（既存の投票とのずれが生じるため）選択肢の文言だけ編集するか、"
                "`/poll close` で締め切って新しく `/poll create` を作成してください。",
                ephemeral=True,
            )
            return

        allow_multiple = _parse_bool(self.allow_multiple_field.value, default=True)
        anonymous = _parse_bool(self.anonymous_field.value, default=True)

        if vote_rows and self.was_anonymous and not anonymous:
            await interaction.response.send_message(
                "❌ すでに匿名で投票されているため、記名式には変更できません。\n"
                "（匿名のつもりで投票した人の名前が表示されてしまうため）",
                ephemeral=True,
            )
            return

        deadline_str: str | None = None
        deadline_input = self.deadline_field.value.strip()
        if deadline_input:
            parsed = None
            for fmt in ("%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M"):
                try:
                    parsed = datetime.datetime.strptime(deadline_input, fmt).replace(tzinfo=JST)
                    break
                except ValueError:
                    continue
            if parsed is None:
                await interaction.response.send_message(
                    "❌ 期限の形式が正しくありません。`YYYY-MM-DD HH:MM` の形式で入力してください。\n例: `2026-06-30 23:59`",
                    ephemeral=True,
                )
                return
            deadline_str = parsed.strftime("%Y-%m-%d %H:%M")

        await db.update_poll(
            self.poll_id,
            question=question,
            options=option_list,
            allow_multiple=allow_multiple,
            is_anonymous=anonymous,
            deadline=deadline_str,
        )

        poll = await db.get_poll(self.poll_id)
        vote_rows = await db.get_poll_votes(self.poll_id)
        voter_names = None if anonymous else build_voter_names(vote_rows, option_list, self.bot_instance)
        embed = build_poll_embed(
            question=question,
            options=option_list,
            vote_rows=vote_rows,
            is_active=bool(poll["is_active"]),
            allow_multiple=allow_multiple,
            deadline=deadline_str,
            voter_names_per_option=voter_names,
        )

        try:
            ch = self.bot_instance.get_channel(poll["channel_id"]) or await self.bot_instance.fetch_channel(
                poll["channel_id"]
            )
            msg = await ch.fetch_message(int(self.poll_id))
            if poll["is_active"]:
                view = PollView(poll_id=self.poll_id, options=option_list)
                self.bot_instance.add_view(view)
                await msg.edit(embed=embed, view=view)
            else:
                await msg.edit(embed=embed)
        except Exception as e:
            logger.warning(f"投票アンケートメッセージの更新に失敗しました (poll_id={self.poll_id}): {e}")

        await interaction.response.send_message("✅ 投票アンケートを編集しました。", ephemeral=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await interaction.response.send_message(
            f"⚠️ エラーが発生しました: {error}", ephemeral=True
        )


class PollTypeChoiceView(discord.ui.View):
    """パネルの「アンケートを作る」ボタンを押した後に出す種類選択"""

    def __init__(self, target_channel: discord.TextChannel, bot_instance: commands.Bot):
        super().__init__(timeout=60)
        self.target_channel = target_channel
        self.bot_instance = bot_instance

    @discord.ui.button(label="投票アンケート", emoji="🗳️", style=discord.ButtonStyle.primary)
    async def create_poll(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(
            PollCreateModal(target_channel=self.target_channel, bot_instance=self.bot_instance)
        )

    @discord.ui.button(label="テキストアンケート", emoji="📝", style=discord.ButtonStyle.success)
    async def create_survey(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(
            SurveyCreateModal(target_channel=self.target_channel, bot_instance=self.bot_instance)
        )


class PollPanelButton(discord.ui.Button):
    def __init__(self):
        super().__init__(
            style=discord.ButtonStyle.primary,
            label="アンケートを作成",
            emoji="➕",
            custom_id="poll_panel_create",
        )

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_message(
            "作成するアンケートの種類を選んでください。",
            view=PollTypeChoiceView(target_channel=interaction.channel, bot_instance=interaction.client),
            ephemeral=True,
        )


class PollPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(PollPanelButton())


def build_voter_names(vote_rows: list, options: list[str], bot: commands.Bot) -> list[list[str]]:
    """選択肢ごとの投票者表示名リストを返す"""
    names_per_option: list[list[str]] = [[] for _ in options]
    for row in vote_rows:
        idx = row["option_index"]
        if 0 <= idx < len(options):
            user = bot.get_user(row["user_id"])
            name = user.display_name if user else f"User {row['user_id']}"
            names_per_option[idx].append(name)
    return names_per_option


# ──────────────────────────────────────────────────────────────
# PollCog
# ──────────────────────────────────────────────────────────────

class PollCog(commands.Cog):
    poll_group = app_commands.Group(name="poll", description="ボタン式の投票アンケート", guild_only=True)
    survey_group = app_commands.Group(name="survey", description="テキスト回答式のアンケート", guild_only=True)
    admin_poll = admin_subgroup("poll", "アンケート作成パネルの設置（管理者用）")

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_load(self):
        attach_admin_subgroups(self)

    async def cog_unload(self):
        detach_admin_subgroups(self)

    @commands.Cog.listener()
    async def on_ready(self):
        """Bot起動・再接続時にアクティブなPoll/SurveyのViewを再登録する"""
        active_polls = await db.get_active_polls()
        for poll in active_polls:
            options = json.loads(poll["options"])
            self.bot.add_view(PollView(poll_id=poll["poll_id"], options=options))

        active_surveys = await db.get_active_surveys()
        for survey in active_surveys:
            self.bot.add_view(SurveyAnswerView(survey_id=survey["survey_id"]))

        self.bot.add_view(PollPanelView())

        if not self._check_expired_polls.is_running():
            self._check_expired_polls.start()

    @tasks.loop(minutes=1)
    async def _check_expired_polls(self):
        """期限切れの投票アンケートを自動締め切りする"""
        # ここで例外を外に出すとループ自体が止まるため必ず握る
        try:
            expired = await db.get_expired_polls()
        except Exception as e:
            logger.error(f"期限切れアンケートの取得に失敗しました: {e}")
            return
        for poll in expired:
            try:
                await db.close_poll(poll["poll_id"])
                ch = self.bot.get_channel(poll["channel_id"])
                if ch:
                    msg = await ch.fetch_message(int(poll["poll_id"]))
                    options = json.loads(poll["options"])
                    vote_rows = await db.get_poll_votes(poll["poll_id"])
                    is_anonymous = bool(poll["is_anonymous"]) if "is_anonymous" in poll.keys() else True
                    voter_names = None if is_anonymous else build_voter_names(vote_rows, options, self.bot)
                    embed = build_poll_embed(
                        question=poll["question"],
                        options=options,
                        vote_rows=vote_rows,
                        is_active=False,
                        allow_multiple=bool(poll["allow_multiple"]),
                        deadline=poll["deadline"],
                        voter_names_per_option=voter_names,
                    )
                    await msg.edit(embed=embed, view=None)
                    await ch.send("⏰ 投票アンケートの時間が終了しました。\n**最終結果:**", embed=embed)
            except Exception as e:
                logger.warning(f"投票アンケートの自動締め切りに失敗しました (poll_id={poll['poll_id']}): {e}")

    # ── /poll create ────────────────────────────────────────────────

    @poll_group.command(
        name="create",
        description="ボタン式の投票アンケートを作成します",
    )
    @app_commands.describe(
        question="アンケートの質問",
        options="選択肢をカンマ区切りで入力（1〜10個）例: 参加 / 霊夢,魔理沙,チルノ",
        allow_multiple="複数選択を許可するか（デフォルト: はい）",
        anonymous="投票を匿名にするか（デフォルト: はい）終了時に非匿名なら誰が何に投票したか表示",
        deadline="締め切り日時（例: 2026-06-30 23:59）省略可",
        channel="投稿するチャンネル（省略時は現在のチャンネル）",
    )
    async def poll(
        self,
        interaction: discord.Interaction,
        question: str,
        options: str,
        allow_multiple: bool = True,
        anonymous: bool = True,
        deadline: Optional[str] = None,
        channel: Optional[discord.TextChannel] = None,
    ):
        if await _reject_if_cannot_post(interaction, channel):
            return
        target_channel = channel or interaction.channel
        option_list = [o.strip() for o in options.split(",") if o.strip()]

        if len(option_list) < 1:
            await interaction.response.send_message(
                "❌ 選択肢を1個以上入力してください。\n例: `参加` または `霊夢,魔理沙,チルノ`",
                ephemeral=True,
            )
            return
        if len(option_list) > 10:
            await interaction.response.send_message(
                "❌ 選択肢は最大10個です。", ephemeral=True
            )
            return

        # deadline のバリデーション
        deadline_str: str | None = None
        if deadline:
            parsed = None
            for fmt in ("%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M"):
                try:
                    parsed = datetime.datetime.strptime(deadline, fmt).replace(tzinfo=JST)
                    break
                except ValueError:
                    continue
            if parsed is None:
                await interaction.response.send_message(
                    "❌ 期限の形式が正しくありません。`YYYY-MM-DD HH:MM` の形式で入力してください。\n例: `2026-06-30 23:59`",
                    ephemeral=True,
                )
                return
            if parsed <= datetime.datetime.now(JST):
                await interaction.response.send_message(
                    "❌ 期限は現在より未来の日時を指定してください。", ephemeral=True
                )
                return
            deadline_str = parsed.strftime("%Y-%m-%d %H:%M")

        embed = build_poll_embed(
            question=question,
            options=option_list,
            vote_rows=[],
            is_active=True,
            creator_name=interaction.user.display_name,
            allow_multiple=allow_multiple,
            deadline=deadline_str,
        )

        await interaction.response.defer(ephemeral=True)
        msg = await target_channel.send(embed=embed)
        poll_id = str(msg.id)

        await db.create_poll(
            poll_id=poll_id,
            channel_id=target_channel.id,
            creator_id=interaction.user.id,
            question=question,
            options=option_list,
            allow_multiple=allow_multiple,
            is_anonymous=anonymous,
            deadline=deadline_str,
        )

        view = PollView(poll_id=poll_id, options=option_list)
        self.bot.add_view(view)
        await msg.edit(view=view)

        detail = ""
        if not allow_multiple:
            detail += "\n・単一選択モード"
        if not anonymous:
            detail += "\n・非匿名モード（終了時に投票者名を表示）"
        if deadline_str:
            detail += f"\n・期限: {deadline_str}"

        await interaction.followup.send(
            f"✅ 投票アンケートを {target_channel.mention} に作成しました！\n"
            f"メッセージID: `{poll_id}`{detail}",
            ephemeral=True,
        )

    # ── /poll close ──────────────────────────────────────────

    @poll_group.command(
        name="close",
        description="投票アンケートを締め切ります（作成者またはサーバー管理者のみ）",
    )
    @app_commands.describe(message_id="締め切る投票メッセージのID")
    async def close_poll(self, interaction: discord.Interaction, message_id: str):
        poll = await db.get_poll(message_id)
        if not poll:
            await interaction.response.send_message(
                "❌ 指定されたIDの投票アンケートが見つかりません。", ephemeral=True
            )
            return

        is_creator = poll["creator_id"] == interaction.user.id
        is_admin = _is_manager(interaction)
        if not is_creator and not is_admin:
            await interaction.response.send_message(
                "❌ 締め切れるのは作成者またはサーバー管理者のみです。", ephemeral=True
            )
            return

        if not poll["is_active"]:
            await interaction.response.send_message(
                "⚠️ このアンケートはすでに終了しています。", ephemeral=True
            )
            return

        await db.close_poll(message_id)

        options = json.loads(poll["options"])
        vote_rows = await db.get_poll_votes(message_id)
        is_anonymous = bool(poll["is_anonymous"]) if "is_anonymous" in poll.keys() else True
        voter_names = None if is_anonymous else build_voter_names(vote_rows, options, self.bot)
        result_embed = build_poll_embed(
            question=poll["question"],
            options=options,
            vote_rows=vote_rows,
            is_active=False,
            allow_multiple=bool(poll["allow_multiple"]),
            deadline=poll["deadline"],
            voter_names_per_option=voter_names,
        )

        try:
            ch = self.bot.get_channel(poll["channel_id"])
            if ch:
                msg = await ch.fetch_message(int(message_id))
                await msg.edit(embed=result_embed, view=None)
        except Exception as e:
            logger.warning(f"投票アンケートメッセージの更新に失敗しました (poll_id={poll['poll_id']}): {e}")

        await interaction.response.send_message(
            "✅ 投票アンケートを締め切りました。\n**最終結果:**",
            embed=result_embed,
        )

    # ── /poll refresh ────────────────────────────────────────

    @poll_group.command(
        name="refresh",
        description="投票アンケートの表示を最新の状態に更新します（作成者またはサーバー管理者のみ）",
    )
    @app_commands.describe(message_id="更新する投票メッセージのID")
    async def poll_refresh(self, interaction: discord.Interaction, message_id: str):
        poll = await db.get_poll(message_id)
        if not poll:
            await interaction.response.send_message(
                "❌ 指定されたIDの投票アンケートが見つかりません。", ephemeral=True
            )
            return

        is_creator = poll["creator_id"] == interaction.user.id
        is_admin = _is_manager(interaction)
        if not is_creator and not is_admin:
            await interaction.response.send_message(
                "❌ 更新できるのは作成者またはサーバー管理者のみです。", ephemeral=True
            )
            return

        options = json.loads(poll["options"])
        vote_rows = await db.get_poll_votes(message_id)
        is_anonymous = bool(poll["is_anonymous"]) if "is_anonymous" in poll.keys() else True
        voter_names = None if is_anonymous else build_voter_names(vote_rows, options, self.bot)
        embed = build_poll_embed(
            question=poll["question"],
            options=options,
            vote_rows=vote_rows,
            is_active=bool(poll["is_active"]),
            allow_multiple=bool(poll["allow_multiple"]),
            deadline=poll["deadline"],
            voter_names_per_option=voter_names,
        )

        try:
            ch = self.bot.get_channel(poll["channel_id"]) or await self.bot.fetch_channel(poll["channel_id"])
            msg = await ch.fetch_message(int(message_id))
            if poll["is_active"]:
                await msg.edit(embed=embed)
            else:
                await msg.edit(embed=embed, view=None)
        except Exception as e:
            logger.warning(f"投票アンケートメッセージの更新に失敗しました (poll_id={message_id}): {e}")
            await interaction.response.send_message(
                "❌ メッセージの更新に失敗しました。", ephemeral=True
            )
            return

        status_note = "（このアンケートはすでに終了しています）" if not poll["is_active"] else ""
        await interaction.response.send_message(
            f"✅ 投票アンケートの表示を更新しました。{status_note}", ephemeral=True
        )

    # ── /poll edit ───────────────────────────────────────────

    @poll_group.command(
        name="edit",
        description="投票アンケートの質問・選択肢などを編集します（作成者またはサーバー管理者のみ）",
    )
    @app_commands.describe(message_id="編集する投票メッセージのID")
    async def edit_poll(self, interaction: discord.Interaction, message_id: str):
        poll = await db.get_poll(message_id)
        if not poll:
            await interaction.response.send_message(
                "❌ 指定されたIDの投票アンケートが見つかりません。", ephemeral=True
            )
            return

        is_creator = poll["creator_id"] == interaction.user.id
        is_admin = _is_manager(interaction)
        if not is_creator and not is_admin:
            await interaction.response.send_message(
                "❌ 編集できるのは作成者またはサーバー管理者のみです。", ephemeral=True
            )
            return

        if not poll["is_active"]:
            await interaction.response.send_message(
                "⚠️ 終了したアンケートは編集できません。", ephemeral=True
            )
            return

        await interaction.response.send_modal(
            PollEditModal(poll_id=message_id, poll_row=poll, bot_instance=self.bot)
        )

    # ── /admin poll panel ──────────────────────────────────────────

    @admin_poll.command(
        name="panel",
        description="ボタンからアンケートを作成できるパネルを設置します（サーバー管理者のみ）",
    )
    @app_commands.describe(channel="設置するチャンネル（省略時は現在のチャンネル）")
    async def poll_panel(
        self,
        interaction: discord.Interaction,
        channel: Optional[discord.TextChannel] = None,
    ):
        if not _is_manager(interaction):
            await interaction.response.send_message(
                "❌ このコマンドはサーバー管理者のみ使用できます。", ephemeral=True
            )
            return

        target_channel = channel or interaction.channel
        embed = discord.Embed(
            title="📋 アンケート作成パネル",
            description=(
                "下のボタンから、投票アンケート（🗳️選択肢に投票）\n"
                "またはテキストアンケート（📝自由記述で回答）を作成できます。"
            ),
            color=discord.Color.blue(),
        )
        await target_channel.send(embed=embed, view=PollPanelView())
        await interaction.response.send_message(
            f"✅ アンケート作成パネルを {target_channel.mention} に設置しました。",
            ephemeral=True,
        )

    # ── /survey create ──────────────────────────────────────────────

    @survey_group.command(
        name="create",
        description="テキスト回答式のアンケートを作成します（モーダルで質問を設定）",
    )
    @app_commands.describe(channel="投稿するチャンネル（省略時は現在のチャンネル）")
    async def survey(
        self,
        interaction: discord.Interaction,
        channel: Optional[discord.TextChannel] = None,
    ):
        if await _reject_if_cannot_post(interaction, channel):
            return
        target_channel = channel or interaction.channel
        modal = SurveyCreateModal(target_channel=target_channel, bot_instance=self.bot)
        await interaction.response.send_modal(modal)

    # ── /survey close ────────────────────────────────────────

    @survey_group.command(
        name="close",
        description="アンケートフォームを締め切ります（作成者またはサーバー管理者のみ）",
    )
    @app_commands.describe(message_id="締め切るアンケートメッセージのID")
    async def close_survey(self, interaction: discord.Interaction, message_id: str):
        survey = await db.get_survey(message_id)
        if not survey:
            await interaction.response.send_message(
                "❌ 指定されたIDのアンケートが見つかりません。", ephemeral=True
            )
            return

        is_creator = survey["creator_id"] == interaction.user.id
        is_admin = _is_manager(interaction)
        if not is_creator and not is_admin:
            await interaction.response.send_message(
                "❌ 締め切れるのは作成者またはサーバー管理者のみです。", ephemeral=True
            )
            return

        if not survey["is_active"]:
            await interaction.response.send_message(
                "⚠️ このアンケートはすでに終了しています。", ephemeral=True
            )
            return

        await db.close_survey(message_id)

        try:
            ch = self.bot.get_channel(survey["channel_id"])
            if ch:
                msg = await ch.fetch_message(int(message_id))
                questions = json.loads(survey["questions"])
                responses = await db.get_survey_responses(message_id)
                embed = build_survey_embed(
                    title=survey["title"],
                    questions=questions,
                    response_count=len(responses),
                    is_active=False,
                )
                await msg.edit(embed=embed, view=None)
        except Exception as e:
            logger.warning(f"アンケートメッセージの更新に失敗しました (survey_id={message_id}): {e}")

        await interaction.response.send_message(
            "✅ アンケートを締め切りました。", ephemeral=True
        )

    # ── /survey edit ─────────────────────────────────────────

    @survey_group.command(
        name="edit",
        description="アンケートのタイトル・質問を編集します（作成者またはサーバー管理者のみ）",
    )
    @app_commands.describe(message_id="編集するアンケートメッセージのID")
    async def edit_survey(self, interaction: discord.Interaction, message_id: str):
        survey = await db.get_survey(message_id)
        if not survey:
            await interaction.response.send_message(
                "❌ 指定されたIDのアンケートが見つかりません。", ephemeral=True
            )
            return

        is_creator = survey["creator_id"] == interaction.user.id
        is_admin = _is_manager(interaction)
        if not is_creator and not is_admin:
            await interaction.response.send_message(
                "❌ 編集できるのは作成者またはサーバー管理者のみです。", ephemeral=True
            )
            return

        if not survey["is_active"]:
            await interaction.response.send_message(
                "⚠️ 終了したアンケートは編集できません。", ephemeral=True
            )
            return

        await interaction.response.send_modal(
            SurveyEditModal(survey_id=message_id, survey_row=survey, bot_instance=self.bot)
        )

    # ── /survey results ──────────────────────────────────────

    @survey_group.command(
        name="results",
        description="アンケートの回答結果を確認します（作成者またはサーバー管理者のみ）",
    )
    @app_commands.describe(message_id="結果を確認するアンケートメッセージのID")
    async def survey_results(self, interaction: discord.Interaction, message_id: str):
        survey = await db.get_survey(message_id)
        if not survey:
            await interaction.response.send_message(
                "❌ 指定されたIDのアンケートが見つかりません。", ephemeral=True
            )
            return

        is_creator = survey["creator_id"] == interaction.user.id
        is_admin = _is_manager(interaction)
        if not is_creator and not is_admin:
            await interaction.response.send_message(
                "❌ 結果を確認できるのは作成者またはサーバー管理者のみです。", ephemeral=True
            )
            return

        responses = await db.get_survey_responses(message_id)
        questions = json.loads(survey["questions"])

        if not responses:
            await interaction.response.send_message(
                f"📝 **{survey['title']}** — まだ回答がありません。", ephemeral=True
            )
            return

        summary_embed = discord.Embed(
            title=f"📊 アンケート結果: {survey['title']}",
            description=(
                f"回答数: **{len(responses)}件**\n\n"
                + "\n".join(f"Q{i + 1}. {q}" for i, q in enumerate(questions))
            ),
            color=discord.Color.gold(),
        )
        embeds: list[discord.Embed] = [summary_embed]

        # 1メッセージのEmbedは10個・合計6000字までなので、収まる範囲だけ個別回答を表示し、
        # 載せきれない場合は全回答をテキストファイルで添付する
        budget = 5500 - len(summary_embed)
        shown = 0
        text_lines = [f"アンケート結果: {survey['title']}", f"回答数: {len(responses)}件", ""]
        for i, row in enumerate(responses):
            answers = json.loads(row["answers"])
            user = self.bot.get_user(row["user_id"])
            user_name = user.display_name if user else f"User {row['user_id']}"

            text_lines.append(f"■ 回答 #{i + 1} — {user_name} ({row.get('created_at', '')})")
            for j, (q, a) in enumerate(zip(questions, answers)):
                text_lines.append(f"Q{j + 1}. {q}")
                text_lines.append(a or "（未入力）")
            text_lines.append("")

            # 途中で1件でも載せられなかったら、以降は順番が飛ばないよう表示しない
            if shown != i or len(embeds) >= 9:
                continue
            resp_embed = discord.Embed(
                title=f"回答 #{i + 1} — {user_name}",
                color=discord.Color.light_grey(),
            )
            for j, (q, a) in enumerate(zip(questions, answers)):
                resp_embed.add_field(
                    name=f"Q{j + 1}. {q}", value=a or "（未入力）", inline=False
                )
            resp_embed.set_footer(text=str(row.get("created_at", "")))
            if len(resp_embed) <= budget:
                budget -= len(resp_embed)
                embeds.append(resp_embed)
                shown += 1

        if shown == len(responses):
            await interaction.response.send_message(embeds=embeds, ephemeral=True)
            return

        embeds.append(discord.Embed(
            description=f"※ ここに表示したのは {shown} 件です。全 {len(responses)} 件は添付ファイルで確認できます。",
            color=discord.Color.light_grey(),
        ))
        result_file = discord.File(
            io.BytesIO("\n".join(text_lines).encode("utf-8-sig")),
            filename=f"survey_{message_id}.txt",
        )
        await interaction.response.send_message(embeds=embeds, file=result_file, ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(PollCog(bot))
