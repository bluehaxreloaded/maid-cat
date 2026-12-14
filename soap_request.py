import asyncio
from pathlib import Path
import records
import discord
from discord.ext import commands, bridge
from perms import command_with_perms
from helpee import find_open_channel, restore_helpee_access, REOPENED_TITLE
from constants import REQUEST_SOAP_CHANNEL_ID, RESTRICTED_ROLE_ID

class CFWCheckView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.select(
        placeholder="Is your console on custom firmware?",
        options=[
            discord.SelectOption(
                label="Yes, my 3DS is on custom firmware", value="yes", emoji="✅"
            ),
            discord.SelectOption(
                label="No, my 3DS is not on custom firmware", value="no", emoji="❌"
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
                title="🔒 Unable to Request SOAP",
                description="Your console must be on custom firmware to receive a SOAP transfer.\n\n"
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
                value="- Hold SELECT while powering on your console\n"
                "- If the Luma3DS configuration menu appears, you have CFW\n"
                "- If it boots normally, you don't have CFW installed",
                inline=False,
            )
            embed.add_field(
                name="No CFW?",
                value="Visit https://3ds.hacks.guide/ to mod your console",
                inline=False,
            )
            await interaction.response.edit_message(embed=embed, view=None)

        else:  # yes
            # ask the second question about region change
            embed = discord.Embed(
                title="🔍 Pre-SOAP Check",
                description="Great, one more thing to check:",
                color=discord.Color.blue(),
            )
            embed.add_field(
                name="Question 2 of 2",
                value="Is your console region-changed?",
                inline=False,
            )
            embed.set_footer(text="Questions? Drop us a line in #soap-help")
            view = RegionChangeView(interaction.user)
            await interaction.response.edit_message(embed=embed, view=view)

class SOAPConfirmView(discord.ui.View):
    """Confirmation step before creating the SOAP channel."""

    def __init__(self, user: discord.Member):
        super().__init__(timeout=None)
        self.user = user

    @discord.ui.button(
        label="Ready to continue",
        style=discord.ButtonStyle.green,
        emoji="🚀",
        custom_id="soap_confirm_button",
    )
    async def confirm_button(
        self, button: discord.ui.Button, interaction: discord.Interaction
    ):
        await interaction.response.defer(ephemeral=True)

        soap_cog = interaction.client.get_cog("SoapCog")
        if not soap_cog:
            embed = discord.Embed(
                title="❌ Error",
                description="Something went wrong on our end. Please let a Staff member know.",
                color=discord.Color.red(),
            )
            await interaction.followup.edit_message(
                interaction.message.id, embed=embed, view=None
            )
            return

        success, channel, message = await soap_cog.create_soap_channel_for_user(
            interaction.guild, self.user, interaction.user, ctx=interaction
        )

        if success:
            embed = discord.Embed(
                title="✅ Ready to Proceed!",
                description=f"We'll perform your SOAP in {channel.mention}.\n\n",
                color=discord.Color.green(),
            )
            embed.set_footer(
                text="Please go there and follow the instructions to get started."
            )
            view = discord.ui.View()
            link_button = discord.ui.Button(
                label="Go to SOAP Channel",
                style=discord.ButtonStyle.link,
                emoji="🧼",
                url=channel.jump_url,
            )
            view.add_item(link_button)
        elif channel:
            embed = discord.Embed(
                title="⚠️ Channel Already Exists",
                description=f"A SOAP channel already exists for {self.user.mention}\n\n"
                f"Channel: {channel.mention}",
                color=discord.Color.orange(),
            )
            view = None
        else:
            embed = discord.Embed(
                title="❌ Error", description=message, color=discord.Color.red()
            )
            view = None

        await interaction.followup.edit_message(
            interaction.message.id, embed=embed, view=view
        )

class RegionChangeView(discord.ui.View):
    def __init__(self, user: discord.Member):
        super().__init__(timeout=None)
        self.user = user

    @discord.ui.select(
        placeholder="Is your console region-changed?",
        options=[
            discord.SelectOption(
                label="Yes, it's region-changed", value="yes", emoji="✅"
            ),
            discord.SelectOption(
                label="No, it's not region-changed", value="no", emoji="❌"
            ),
            discord.SelectOption(label="I'm not sure", value="unsure", emoji="❓"),
        ],
    )
    async def region_select(
        self, select: discord.ui.Select, interaction: discord.Interaction
    ):
        region_answer = select.values[0]

        if region_answer == "no":
            embed = discord.Embed(
                title="🔒 Unable to Request SOAP",
                description="Your console must be region-changed to receive a SOAP transfer.\n\n"
                "Please region-change your console first:",
                color=discord.Color.red(),
            )
            embed.add_field(
                name="Region Change Guide",
                value="https://3ds.hacks.guide/region-changing.html",
                inline=False,
            )
            await interaction.response.edit_message(embed=embed, view=None)

        elif region_answer == "unsure":
            embed = discord.Embed(
                title="❓ How to Check Region Change",
                description="To check if your console is region-changed:",
                color=discord.Color.orange(),
            )
            embed.add_field(
                name="Steps",
                value="- Go to System Settings\n"
                "- Check if your region settings match a different region than original\n"
                "- If your console was originally from one region (e.g., JPN) but now shows another (e.g., USA), it's region-changed",
                inline=False,
            )
            embed.add_field(
                name="Need to region change?",
                value="Visit https://3ds.hacks.guide/region-changing.html",
                inline=False,
            )
            await interaction.response.edit_message(embed=embed, view=None)

        else:  # yes
            # show confirmation before creating channel
            embed = discord.Embed(
                title="📄 Pre-SOAP Information",
                description=(
                    "You will be given a SOAP channel to perform your transfer. Please...\n"
                    "- **Have your Nintendo 3DS on-hand**, ready to power on.\n"
                    "- **Be ready to get files off your console** using the SD card or FTPD over Wi‑Fi.\n"
                    "- **Set aside 5-10 minutes**, ensure you are ready for the directions."
                ),
                color=discord.Color.blue(),
            )
            embed.set_footer(
                text="When you’re ready, click the button below to create your SOAP channel."
            )
            view = SOAPConfirmView(self.user)
            await interaction.response.edit_message(embed=embed, view=view)

    async def create_soap_channel(self, interaction: discord.Interaction):
        # defer the interaction first to prevent timeout
        await interaction.response.defer(ephemeral=True)

        soap_cog = interaction.client.get_cog("SoapCog")

        if not soap_cog:
            embed = discord.Embed(
                title="❌ Error",
                description="Something went wrong on our end. Please let a Staff member know.",
                color=discord.Color.red(),
            )
            await interaction.followup.edit_message(
                interaction.message.id, embed=embed, view=None
            )
            return

        # call the soap function
        success, channel, message = await soap_cog.create_soap_channel_for_user(
            interaction.guild, self.user, interaction.user, ctx=interaction
        )

        if success:
            embed = discord.Embed(
                title="✅ Ready to Proceed!",
                description=f"We'll perform your SOAP in {channel.mention}.\n\n",
                color=discord.Color.green(),
            )

            embed.set_footer(
                text="Please go there and follow the instructions to get started."
            )

            # button to go to soap channel
            view = discord.ui.View()
            link_button = discord.ui.Button(
                label="Go to SOAP Channel",
                style=discord.ButtonStyle.link,
                emoji="🧼",
                url=channel.jump_url,
            )
            view.add_item(link_button)
        elif channel:  # channel already exists
            embed = discord.Embed(
                title="⚠️ Channel Already Exists",
                description=f"A SOAP channel already exists for {self.user.mention}\n\n"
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

class SOAPRequestView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Request SOAP",
        style=discord.ButtonStyle.primary,
        emoji="🧼",
        custom_id="soap_request_button",
    )
    async def request_soap_button(
        self, button: discord.ui.Button, interaction: discord.Interaction
    ):
        from constants import (
            SOAP_CHANNEL_SUFFIX,
            SOAP_CHANNEL_CATEGORY_ID,
            MANUAL_SOAP_CATEGORY_ID,
        )

        # check if user already has a SOAP channel (only in the SOAP categories)
        existing_channel = find_open_channel(
            interaction.guild,
            interaction.user,
            [SOAP_CHANNEL_CATEGORY_ID, MANUAL_SOAP_CATEGORY_ID],
            SOAP_CHANNEL_SUFFIX,
        )

        if existing_channel:
            embed = discord.Embed(
                title="⚠️ Channel Already Exists",
                description=f"You already have a SOAP channel!\n\n"
                f"Please go to: {existing_channel.mention}",
                color=discord.Color.orange(),
            )
            await interaction.response.send_message(embed=embed, ephemeral=True)
            # they may have lost access by leaving and rejoining the server
            await restore_helpee_access(existing_channel, interaction.user)
            return

        # restricted users can't open a channel; Staff are told they tried.
        # Both checks run at once, since the button only has 3 seconds to answer
        restriction, limit = await asyncio.gather(
            records.restriction_for(interaction.user), records.soap_limit_for(interaction.user)
        )
        if restriction:
            await interaction.response.send_message(embed=records.restricted_embed("SOAP", restriction), ephemeral=True)
            await records.log_restricted_attempt(
                interaction.guild, interaction.user, "SOAP", "Pressed Request SOAP", restriction
            )
            return

        # a helpee who left and rejoined gets their archived channel back instead of a new one
        soap_cog = interaction.client.get_cog("SoapCog")
        archived_channel = (
            soap_cog.find_reopenable_channel(interaction.guild, interaction.user, is_soap=True)
            if soap_cog
            else None
        )
        if archived_channel:
            await interaction.response.defer(ephemeral=True)
            await soap_cog.reopen_channel(archived_channel, interaction.user, is_soap=True)
            embed = discord.Embed(
                title=REOPENED_TITLE,
                description=f"Welcome back! We've reopened your SOAP channel.\n\n"
                f"Please go to: {archived_channel.mention}",
                color=discord.Color.green(),
            )
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        # someone who's had as many SOAPs as the limit allows is stopped before the questions
        if limit:
            await interaction.response.send_message(embed=records.limit_embed(limit), ephemeral=True)
            await records.log_limit_hit(interaction.guild, interaction.user, "Pressed Request SOAP", limit)
            return

        # no existing channel, proceed with the form
        embed = discord.Embed(
            title="🔍 Pre-SOAP Check",
            description="Let's ensure your 3DS is ready to be SOAPed.",
            color=discord.Color.blue(),
        )
        embed.add_field(
            name="Question 1 of 2",
            value="Is your console on custom firmware?",
            inline=False,
        )
        embed.set_footer(text="Questions? Drop us a line in #soap-help")

        view = CFWCheckView()
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

class SOAPRequestCog(commands.Cog):
    def __init__(self, bot: discord.Bot):
        self.bot = bot

    def _create_soap_request_embed_and_view(self):
        """Helper method to create the SOAP request embed and view"""
        embed = discord.Embed(
            title="🧼 SOAP Request",
            description="This is where you can request a SOAP Transfer, which allows region-changed Nintendo 3DS consoles to access the eShop, Pokemon Bank, and more.\n\n"
            "**Before requesting:**\n"
            "- Ensure your 3DS is modded and region-changed\n"
            "- Have your serial number ready\n"
            "- Be ready to get files off your console",
            color=discord.Color.blue(),
        )
        embed.set_footer(text="Click the button below to request a SOAP transfer.")
        view = SOAPRequestView()

        # Try to load the image file
        file = None
        try:
            path = Path(__file__).parent / "assets" / "SOAPTransfer.webp"
            file = discord.File(fp=path, filename="SOAPTransfer.webp")
            embed.set_image(url="attachment://SOAPTransfer.webp")
        except FileNotFoundError as e:
            print(f"Error: Could not find assets/SOAPTransfer.webp - {e}")
            pass

        return embed, view, file

    # This fixes broken embeds if the bot stops.
    @commands.Cog.listener()
    async def on_ready(self):
        self.bot.add_view(SOAPRequestView())

    @command_with_perms(
        name="requestsoap",
        min_role="Soaper",
        help="Creates an embed with a button for SOAP requests",
    )
    async def requestsoap(self, ctx):
        # Slash commands still need an answer, so acknowledge privately before the purge
        is_slash = isinstance(ctx, bridge.BridgeApplicationContext)
        if is_slash:
            await ctx.defer(ephemeral=True)
        if ctx.channel.id == REQUEST_SOAP_CHANNEL_ID:
            try:
                await ctx.channel.purge(limit=None)
            except discord.Forbidden:
                print("No permission to clear messages in request SOAP channel")
            except Exception as e:
                print(f"Error clearing request SOAP channel: {e}")
        # Send instead of reply, since the purge deletes the command message
        embed, view, file = self._create_soap_request_embed_and_view()
        if file:
            await ctx.channel.send(embed=embed, view=view, file=file)
        else:
            await ctx.channel.send(embed=embed, view=view)
        if is_slash:
            await ctx.respond("Posted.", ephemeral=True)

def setup(bot):
    return bot.add_cog(SOAPRequestCog(bot))
