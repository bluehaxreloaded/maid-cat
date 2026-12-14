""".undosoap: take back a SOAP that was recorded by mistake, like a .soapnormal in the wrong channel.

It removes Maidy's record of the channel's latest SOAP and takes it off the counters. It doesn't undo anything
on Nintendo's side: a system transfer that really happened stays done, and its donor stays on cooldown.
"""

from datetime import timezone

import discord
from discord.ext import commands
from discord.ext.bridge import BridgeOption

import db
import records
from log import log_to_soaper_log
from perms import command_with_perms

CONFIRM_SECONDS = 60


def transfer_lines(transfer: dict) -> list[str]:
    """What a Soaper needs to recognise the SOAP before removing it."""
    at = int(transfer["completed_at"].replace(tzinfo=timezone.utc).timestamp())
    how = "Lottery" if transfer["outcome"] == "lottery" else transfer["method"].capitalize()
    lines = [f"**Helpee:** <@{transfer['user_id']}>", f"**Done:** <t:{at}:f> (<t:{at}:R>)", f"**How:** {how}"]
    if transfer["soaper_id"]:
        lines.append(f"**Soaper:** <@{transfer['soaper_id']}>")
    if transfer["serial"]:
        lines.append(f"**Serial:** `{transfer['serial']}`")
    if transfer["donor"]:
        lines.append(f"**Donor:** `{transfer['donor']}`")
    return lines


class UndoSoapView(discord.ui.View):
    def __init__(self, cog, ctx, channel: discord.abc.GuildChannel, transfer: dict):
        super().__init__(timeout=CONFIRM_SECONDS, disable_on_timeout=True)
        self.cog, self.ctx, self.channel, self.transfer = cog, ctx, channel, transfer

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.ctx.author.id:
            await interaction.response.send_message("Only the Soaper who ran this can use these buttons.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Remove it", style=discord.ButtonStyle.danger)
    async def confirm(self, button: discord.ui.Button, interaction: discord.Interaction):
        self.stop()
        if not await records.remove_transfer(self.transfer, self.channel.id):
            await interaction.response.edit_message(
                content="That SOAP was already removed, or the database couldn't be reached.", embed=None, view=None
            )
            return
        tracker = self.cog.bot.get_cog("TrackerCog")
        if tracker:
            tracker.decrement_soap_count()
        embed = discord.Embed(
            title="SOAP removed",
            description="\n".join(transfer_lines(self.transfer)),
            color=discord.Color.green(),
        )
        embed.set_footer(text="Only the record was removed. A system transfer that happened stays done.")
        await interaction.response.edit_message(embed=embed, view=None)
        if tracker and interaction.guild:
            await tracker.update_trackers(interaction.guild)
        await log_to_soaper_log(self.ctx, f"Undid the SOAP recorded in #{self.channel.name}")

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, button: discord.ui.Button, interaction: discord.Interaction):
        self.stop()
        await interaction.response.edit_message(content="Nothing was removed.", embed=None, view=None)


class UndoSoapCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @command_with_perms(
        min_role="Soaper",
        name="undosoap",
        aliases=["unsoap"],
        help="Removes the last SOAP recorded in a channel, if it was recorded by mistake",
    )
    async def undosoap(
        self,
        ctx,
        channel: BridgeOption(
            discord.TextChannel, "The SOAP channel, if not this one", required=False
        ) = None,
    ):
        channel = channel or ctx.channel
        if not db.enabled():
            await ctx.respond("Undoing a SOAP needs the database, which isn't set up.", ephemeral=True)
            return
        transfer = await records.latest_soap(channel.id)
        if not transfer:
            await ctx.respond(f"There's no SOAP recorded for {channel.mention}.", ephemeral=True)
            return
        embed = discord.Embed(
            title="Remove this SOAP?",
            description="\n".join(transfer_lines(transfer)),
            color=discord.Color.orange(),
        )
        embed.set_footer(text="It comes off the counters and stats. Nothing changes on Nintendo's side.")
        await ctx.respond(embed=embed, view=UndoSoapView(self, ctx, channel, transfer), ephemeral=True)


def setup(bot):
    bot.add_cog(UndoSoapCog(bot))
