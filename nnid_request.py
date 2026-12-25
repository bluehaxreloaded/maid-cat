from pathlib import Path
import records
import discord
from discord.ext import commands, bridge
from perms import command_with_perms
from helpee import find_open_channel, restore_helpee_access, REOPENED_TITLE
from nnid_terms import BOTH_CONSOLES, SOURCE, TARGET
from constants import (
    REQUEST_NNID_CHANNEL_ID,
    NNID_CHANNEL_SUFFIX,
    NNID_CHANNEL_CATEGORY_ID,
)

class FilesCheckView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.select(
        placeholder="Do you have one of the required files?",
        options=[
            discord.SelectOption(
                label="Yes, I have one of the three files listed above",
                value="yes",
                emoji="✅",
            ),
            discord.SelectOption(
                label="No, I don't have any files", value="no", emoji="❌"
            ),
            discord.SelectOption(label="I'm not sure", value="unsure", emoji="❓"),
        ],
    )
    async def files_select(
        self, select: discord.ui.Select, interaction: discord.Interaction
    ):
        files_answer = select.values[0]

        if files_answer == "no":
            embed = discord.Embed(
                title="🔒 Unable to Request NNID Transfer",
                description="We need to have one of the following files from your **source console** (the one your NNID is on **NOW**) to perform a transfer.\n\n"
                "- `essential.exefs`\n"
                "- a NAND backup\n"
                "- `OTP.bin` and your source console's serial number\n\n"
                "Please find one of these from your source console before requesting.",
                color=discord.Color.red(),
            )
            embed.set_footer(
                text="If you modded your console, try locating the NAND backup you originally made."
            )
            await interaction.response.edit_message(embed=embed, view=None)

        elif files_answer == "unsure":
            embed = discord.Embed(
                title="❓ What Files Do I Need?",
                description="To do a transfer, we need one of the following from your **source console** (the one your NNID is on **NOW**). You were asked to back up your NAND when you modded your console, so check all of your backups for one of these.",
                color=discord.Color.orange(),
            )
            embed.add_field(
                name="Accepted files",
                value="- `essential.exefs`\n- a NAND backup\n- `OTP.bin` and your source console's serial number",
                inline=False,
            )
            await interaction.response.edit_message(embed=embed, view=None)

        else:  # yes or nand
            # ask about source console being broken/inaccessible
            embed = discord.Embed(
                title="🔍 Pre-NNID Transfer Check",
                description="Great, one more thing to check:",
                color=discord.Color.orange(),
            )
            embed.add_field(
                name="Question 2 of 3",
                value="Do either of the following apply to you?\n"
                "• Your **source console** (the one your NNID is on **NOW**) is broken or inaccessible\n"
                "• Your source console is a New 3DS/2DS and you want to transfer to an Old 3DS/2DS",
                inline=False,
            )
            embed.set_footer(text="Questions? Ask in #soap-help.")
            view = BrokenConsoleCheckView(interaction.user)
            await interaction.response.edit_message(embed=embed, view=view)

class BrokenConsoleCheckView(discord.ui.View):
    def __init__(self, user: discord.Member):
        super().__init__(timeout=None)
        self.user = user

    @discord.ui.select(
        placeholder="Do either of the following apply to you?",
        options=[
            discord.SelectOption(
                label="The console my NNID is on now (source) is broken/inaccessible",
                value="broken",
                emoji="✅",
            ),
            discord.SelectOption(
                label="I'm transferring from a New 3DS/2DS to an Old 3DS/2DS",
                value="new_to_old",
                emoji="✅",
            ),
            discord.SelectOption(
                label="No, neither applies to me", value="no", emoji="❌"
            ),
            discord.SelectOption(label="I'm not sure", value="unsure", emoji="❓"),
        ],
    )
    async def broken_console_select(
        self, select: discord.ui.Select, interaction: discord.Interaction
    ):
        broken_answer = select.values[0]

        if broken_answer == "broken":
            # Ask why the console is inaccessible; we cannot help if sold or given away
            embed = discord.Embed(
                title="🔍 Pre-NNID Transfer Check",
                description="Why is your source console (the one your NNID is on **NOW**) inaccessible?",
                color=discord.Color.orange(),
            )
            embed.add_field(
                name="Question 2b of 3",
                value="Select the reason that best applies:",
                inline=False,
            )
            embed.set_footer(text="Questions? Ask in #soap-help.")
            view = BrokenReasonView(self.user)
            await interaction.response.edit_message(embed=embed, view=view)

        elif broken_answer == "new_to_old":
            # New-to-Old transfer: go straight to CFW check
            embed = discord.Embed(
                title="🔍 Pre-NNID Transfer Check",
                description="Great, one more thing to check:",
                color=discord.Color.orange(),
            )
            embed.add_field(
                name="Question 3 of 3",
                value=f"Is your **{TARGET}** (the console you want your NNID to **MOVE TO**) on custom firmware?",
                inline=False,
            )
            embed.set_footer(text="Questions? Ask in #soap-help.")
            view = CFWCheckView(self.user)
            await interaction.response.edit_message(embed=embed, view=view)

        elif broken_answer == "no":
            embed = discord.Embed(
                title="🔒 Unable to Request NNID Transfer",
                description="For safety reasons, we only perform NNID transfers if:\n"
                "• Your source console is broken or inaccessible, OR\n"
                "• You're transferring from a New 3DS/2DS to an Old 3DS/2DS\n\n"
                "If your source console still works and you're not doing a New 3DS/2DS to Old 3DS/2DS transfer, you can perform a **system transfer** directly on your console to transfer your NNID. This is the official method and doesn't require our assistance.\n\n"
                "**To perform a system transfer:**\n"
                "1. Go to System Settings → Other Settings on both consoles\n"
                "2. Select 'System Transfer'\n"
                "3. Follow the on-screen instructions",
                color=discord.Color.red(),
            )
            embed.set_footer(
                text="If anything happens to your console, you can request a transfer here."
            )
            await interaction.response.edit_message(embed=embed, view=None)

        elif broken_answer == "unsure":
            embed = discord.Embed(
                title="❓ What Applies to Me?",
                description="We can help with NNID transfers if either of the following applies:",
                color=discord.Color.orange(),
            )
            embed.add_field(
                name="Broken or Inaccessible Console",
                value="Your source console is considered broken or inaccessible if:\n"
                "• Won't power on\n"
                "• Has a broken screen\n"
                "• Has hardware damage preventing normal use\n"
                "• Has a brick (software issue preventing boot)\n"
                "• Lost or stolen\n\n"
                "**We cannot assist** if the console was sold or given away (risk of tampering with another user's NNID).",
                inline=False,
            )
            embed.add_field(
                name="New 3DS/2DS to Old 3DS/2DS Transfer",
                value="If your source console is a New 3DS or New 2DS and you want to transfer to an Old 3DS or Old 2DS, we can help with that transfer.",
                inline=False,
            )
            embed.add_field(
                name="Neither Applies?",
                value="If your console still works normally and you're not doing a New 3DS/2DS to Old 3DS/2DS transfer, you should perform a **system transfer** instead. This is the official method and doesn't require our assistance.",
                inline=False,
            )
            await interaction.response.edit_message(embed=embed, view=None)

class BrokenReasonView(discord.ui.View):
    """Asks why the source console is inaccessible; rejects if sold or given away."""

    def __init__(self, user: discord.Member):
        super().__init__(timeout=None)
        self.user = user

    @discord.ui.select(
        placeholder="Why is your source console inaccessible?",
        options=[
            discord.SelectOption(
                label="Broken (won't power on, damaged, bricked, etc.)",
                value="broken",
                emoji="🔧",
            ),
            discord.SelectOption(
                label="Lost",
                value="lost",
                emoji="🔍",
            ),
            discord.SelectOption(
                label="Stolen",
                value="stolen",
                emoji="🚨",
            ),
            discord.SelectOption(
                label="Given away",
                value="given_away",
                emoji="🎁",
            ),
            discord.SelectOption(
                label="Sold",
                value="sold",
                emoji="💰",
            ),
        ],
    )
    async def reason_select(
        self, select: discord.ui.Select, interaction: discord.Interaction
    ):
        reason = select.values[0]

        if reason in ["given_away", "sold"]:
            embed = discord.Embed(
                title="🔒 Unable to Request NNID Transfer",
                description=(
                    "We cannot perform NNID transfers when the source console was **sold** or **given away**.\n\n"
                    "Doing it could mess with the new owner's Nintendo Network ID, since we can only transfer every NNID linked to a console at once."
                ),
                color=discord.Color.red(),
            )
            embed.set_footer(
                text="Think this is a mistake? Please ask an NNIDer or Staff member."
            )
            await interaction.response.edit_message(embed=embed, view=None)

        else:  # broken, lost, stolen
            embed = discord.Embed(
                title="🔍 Pre-NNID Transfer Check",
                description="Great, one more thing to check:",
                color=discord.Color.orange(),
            )
            embed.add_field(
                name="Question 3 of 3",
                value=f"Is your **{TARGET}** (the console you want your NNID to **MOVE TO**) on custom firmware?",
                inline=False,
            )
            embed.set_footer(text="Questions? Ask in #soap-help.")
            view = CFWCheckView(self.user)
            await interaction.response.edit_message(embed=embed, view=view)

class CFWCheckView(discord.ui.View):
    def __init__(self, user: discord.Member):
        super().__init__(timeout=None)
        self.user = user

    @discord.ui.select(
        placeholder="Is the console you're moving to on custom firmware?",
        options=[
            discord.SelectOption(
                label="Yes, the console I'm moving to is on custom firmware",
                value="yes",
                emoji="✅",
            ),
            discord.SelectOption(
                label="No, the console I'm moving to is not on custom firmware",
                value="no",
                emoji="❌",
            ),
            discord.SelectOption(label="I'm not sure", value="unsure", emoji="❓"),
        ],
    )
    async def cfw_select(
        self, select: discord.ui.Select, interaction: discord.Interaction
    ):
        cfw_answer = select.values[0]

        if cfw_answer == "no":
            embed = discord.Embed(
                title="🔒 Unable to Request NNID Transfer",
                description="Your target console (the one you want your NNID to **MOVE TO**) must be on custom firmware to receive an NNID transfer.\n\n"
                "Please visit the guide below to mod your console:",
                color=discord.Color.red(),
            )
            embed.add_field(
                name="3DS Hacks Guide", value="https://3ds.hacks.guide/", inline=False
            )
            await interaction.response.edit_message(embed=embed, view=None)

        elif cfw_answer == "unsure":
            embed = discord.Embed(
                title="❓ How to Check for CFW",
                description="Follow these steps to check if your 3DS is modded:",
                color=discord.Color.orange(),
            )
            embed.add_field(
                name="Steps",
                value="• Hold SELECT while powering on your console\n"
                "• If the Luma3DS configuration menu appears, you have CFW\n"
                "• If it boots normally, you don't have CFW installed",
                inline=False,
            )
            embed.add_field(
                name="No CFW?",
                value="Visit https://3ds.hacks.guide/ to mod your console",
                inline=False,
            )
            await interaction.response.edit_message(embed=embed, view=None)

        else:
            # create NNID channel automatically
            await self.create_nnid_channel(interaction)

    async def create_nnid_channel(self, interaction: discord.Interaction):
        # defer the interaction first to prevent timeout
        await interaction.response.defer(ephemeral=True)

        nnid_cog = interaction.client.get_cog("NNIDCog")

        if not nnid_cog:
            embed = discord.Embed(
                title="❌ Error",
                description="Something went wrong on our end. Please let a Staff member know.",
                color=discord.Color.red(),
            )
            await interaction.followup.edit_message(
                interaction.message.id, embed=embed, view=None
            )
            return

        # call the nnid function
        success, channel, message = await nnid_cog.create_nnid_channel_for_user(
            interaction.guild, self.user, interaction.user, ctx=interaction
        )

        if success:
            embed = discord.Embed(
                title="✅ Ready to Proceed!",
                description=f"We'll perform your NNID transfer in {channel.mention}.\n\n",
                color=discord.Color.green(),
            )

            embed.set_footer(
                text="Please go there and follow the instructions to get started."
            )

            # button to go to nnid channel
            view = discord.ui.View()
            link_button = discord.ui.Button(
                label="Go to NNID Channel",
                style=discord.ButtonStyle.link,
                emoji="🔄",
                url=channel.jump_url,
            )
            view.add_item(link_button)
        elif channel:  # channel already exists
            embed = discord.Embed(
                title="⚠️ Channel Already Exists",
                description=f"An NNID channel already exists for {interaction.user.mention}\n\n"
                f"Channel: {channel.mention}",
                color=discord.Color.orange(),
            )
            view = None
        else:  # error occurred
            embed = discord.Embed(
                title="❌ Error", description=message, color=discord.Color.red()
            )
            view = None

        await interaction.followup.edit_message(
            interaction.message.id, embed=embed, view=view
        )

class NNIDRequestView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Request NNID Transfer",
        style=discord.ButtonStyle.primary,
        emoji="🔄",
        custom_id="nnid_request_button",
    )
    async def request_nnid_button(
        self, button: discord.ui.Button, interaction: discord.Interaction
    ):
        # check if user already has a NNID channel (only in the NNID category)
        existing_channel = find_open_channel(
            interaction.guild,
            interaction.user,
            [NNID_CHANNEL_CATEGORY_ID],
            NNID_CHANNEL_SUFFIX,
        )

        if existing_channel:
            embed = discord.Embed(
                title="⚠️ Channel Already Exists",
                description=f"You already have an NNID channel!\n\n"
                f"Please go to: {existing_channel.mention}",
                color=discord.Color.orange(),
            )
            await interaction.response.send_message(embed=embed, ephemeral=True)
            # they may have lost access by leaving and rejoining the server
            await restore_helpee_access(existing_channel, interaction.user)
            return

        # restricted users can't open a channel; Staff are told they tried
        restriction = await records.restriction_for(interaction.user)
        if restriction:
            await interaction.response.send_message(embed=records.restricted_embed("NNID", restriction), ephemeral=True)
            await records.log_restricted_attempt(
                interaction.guild, interaction.user, "NNID", "Pressed Request NNID Transfer", restriction
            )
            return

        # a helpee who left and rejoined gets their archived channel back instead of a new one
        soap_cog = interaction.client.get_cog("SoapCog")
        archived_channel = (
            soap_cog.find_reopenable_channel(interaction.guild, interaction.user, is_soap=False)
            if soap_cog
            else None
        )
        if archived_channel:
            await interaction.response.defer(ephemeral=True)
            await soap_cog.reopen_channel(archived_channel, interaction.user, is_soap=False)
            embed = discord.Embed(
                title=REOPENED_TITLE,
                description=f"Welcome back! We've reopened your NNID channel.\n\n"
                f"Please go to: {archived_channel.mention}",
                color=discord.Color.green(),
            )
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        # no existing channel, proceed with the form
        embed = discord.Embed(
            title="🔍 Pre-NNID Transfer Check",
            description="Let's ensure you have everything ready for your NNID transfer.",
            color=discord.Color.orange(),
        )
        embed.add_field(
            name="Question 1 of 3",
            value=f"Do you have one of the required files (see above) from your **{SOURCE}** (the one your NNID is on **NOW**)?",
            inline=False,
        )
        embed.set_footer(text="Questions? Ask in #soap-help.")

        view = FilesCheckView()
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

class NNIDRequestCog(commands.Cog):
    def __init__(self, bot: discord.Bot):
        self.bot = bot

    def _create_nnid_request_embed_and_view(self):
        """Helper method to create the NNID request embed and view"""
        embed = discord.Embed(
            title="🔄 NNID Transfer Request",
            description="This is where you can request an NNID transfer, which moves your Nintendo Network ID from one console to another.\n\n"
            f"{BOTH_CONSOLES}\n\n"
            "**Before requesting:**\n"
            "- Ensure you have one of the following files from your **source console** (your NNID is on it **NOW**):\n"
            "  - `essential.exefs`\n"
            "  - NAND backup\n"
            "  - `OTP.bin` and your source console's serial number\n"
            "- Be ready to get files off your **target console** (your NNID will **MOVE TO** it)\n"
            "- Have your target console's serial number ready, and your source console's if you have it\n\n"
            "We'll ask for each console's file in your channel, so you don't need to rename anything.",
            color=discord.Color.orange(),
        )
        embed.set_footer(text="Click the button below to request an NNID transfer.")
        view = NNIDRequestView()

        # Try to load the image file
        file = None
        try:
            path = Path(__file__).parent / "assets" / "NNIDTransfer.webp"
            file = discord.File(fp=path, filename="NNIDTransfer.webp")
            embed.set_image(url="attachment://NNIDTransfer.webp")
        except FileNotFoundError as e:
            print(f"Error: Could not find assets/NNIDTransfer.webp - {e}")
            pass

        return embed, view, file

    # This fixes broken embeds if the bot stops.
    @commands.Cog.listener()
    async def on_ready(self):
        self.bot.add_view(NNIDRequestView())

    @command_with_perms(
        name="requestnnid",
        min_role="Soaper",
        help="Creates an embed with a button for NNID transfer requests",
    )
    async def requestnnid(self, ctx):
        # Slash commands still need an answer, so acknowledge privately before the purge
        is_slash = isinstance(ctx, bridge.BridgeApplicationContext)
        if is_slash:
            await ctx.defer(ephemeral=True)
        if ctx.channel.id == REQUEST_NNID_CHANNEL_ID:
            try:
                await ctx.channel.purge(limit=None)
            except discord.Forbidden:
                print("No permission to clear messages in request NNID channel")
            except Exception as e:
                print(f"Error clearing request NNID channel: {e}")
        # Send instead of reply, since the purge deletes the command message
        embed, view, file = self._create_nnid_request_embed_and_view()
        if file:
            await ctx.channel.send(embed=embed, view=view, file=file)
        else:
            await ctx.channel.send(embed=embed, view=view)
        if is_slash:
            await ctx.respond("Posted.", ephemeral=True)

def setup(bot):
    return bot.add_cog(NNIDRequestCog(bot))
