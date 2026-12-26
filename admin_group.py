"""管理者用スラッシュコマンドをまとめる /admin グループ。

Discord のスラッシュコマンドは1つのBotにつき最上位100個までなので、
管理者用コマンドは /admin の下に機能ごとのサブグループとしてぶら下げる
（例: /admin territory draw）。

各 Cog ではクラス属性として admin_subgroup(...) を定義し、そこにコマンドを生やす。
cog_load で attach_admin_subgroups(self) を呼ぶと、Cog インスタンスに束縛済みの
サブグループが /admin の下へ付け替えられる。

表示・実行できる人は /admin 単位でしか決められない（Discord の仕様）。
既定は「サーバー管理」権限を持つ人。管理者権限が必要なものは各コマンド内で確認する。
"""
import discord
from discord import app_commands
from discord.ext import commands

_SUBGROUP_MARK = "admin_subgroup"

admin_group = app_commands.Group(
    name="admin",
    description="管理者用コマンド（パネル設置・イベント運営など）",
    guild_only=True,
    default_permissions=discord.Permissions(manage_guild=True),
)


def admin_subgroup(name: str, description: str) -> app_commands.Group:
    """/admin <name> になるサブグループを作る（Cog のクラス属性として使う）"""
    return app_commands.Group(name=name, description=description, extras={_SUBGROUP_MARK: True})


def attach_admin_subgroups(cog: commands.Cog) -> None:
    """Cog の admin_subgroup を /admin の下に付け替える。cog_load から呼ぶ。

    cog_load は Cog のコマンドがツリーに登録される前に呼ばれるので、
    ここでリストから外したサブグループは最上位コマンドとしては登録されない。
    """
    keep = []
    attached = []
    for command in cog.__cog_app_commands__:
        if isinstance(command, app_commands.Group) and command.extras.get(_SUBGROUP_MARK):
            admin_group.add_command(command, override=True)
            attached.append(command)
        else:
            keep.append(command)
    cog.__cog_app_commands__ = keep
    cog._attached_admin_subgroups = attached

    tree = cog.bot.tree
    if tree.get_command(admin_group.name) is None:
        tree.add_command(admin_group)


def detach_admin_subgroups(cog: commands.Cog) -> None:
    """attach_admin_subgroups で付けたサブグループを外す。cog_unload から呼ぶ。"""
    for command in getattr(cog, "_attached_admin_subgroups", []):
        if admin_group.get_command(command.name) is command:
            admin_group.remove_command(command.name)
    cog._attached_admin_subgroups = []
    if not admin_group.commands:
        cog.bot.tree.remove_command(admin_group.name)
