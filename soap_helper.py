import discord
import json
import re
from pathlib import Path
from discord.ext import commands
import constants
import records
from perms import command_with_perms
from helpee import CHANGED_TO_KOREA_NOTE, add_case_note, case_notes, safe_note_text
from constants import (
    SOAPER_ROLE_ID,
    AWAITING_EMOTE_ID,
    SOAP_COMPLETION_AUTO_CLOSE_MINUTES,
)


def _load_error_info(error_code: str) -> dict | None:
    """Load a single error definition from error_codes.json."""
    error_codes_path = Path(__file__).parent / "error_codes.json"
    try:
        with open(error_codes_path, "r", encoding="utf-8") as f:
            raw_db = json.load(f)

        error_codes_db: dict[str, dict] = {}

        for key, value in raw_db.items():
            if key == "groups" and isinstance(value, dict):
                for group in value.values():
                    codes = list(group.get("codes", []))
                    # Expand inclusive ranges like ["003-4000", "003-4099"]
                    for start, end in group.get("ranges", []):
                        prefix = start[:4]
                        for n in range(int(start[4:]), int(end[4:]) + 1):
                            codes.append(f"{prefix}{n:04d}")
                    template = {k: v for k, v in group.items() if k not in ("codes", "ranges")}
                    for code in codes:
                        if isinstance(code, str):
                            error_codes_db[code] = template
            elif isinstance(value, dict):
                error_codes_db[key] = value

        return error_codes_db.get(error_code)
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def _format_steps(steps: list, level: int = 0) -> str:
    """Formats the list of steps so it can be sent within Discord."""
    output = []
    stepNum = 0
    for step in steps:
        if isinstance(step, list):
            # Sub-steps of the step before; they don't take a number of their own at this level
            output.append(_format_steps(step, level + 1))
        else:
            stepNum += 1
            output.append(("  " * level) + str(stepNum) + ". " + step)

    return "\n".join(output)


async def _request_soaper(interaction: discord.Interaction):
    """Ping the Soapers because the helpee needs help the SOAP helper doesn't cover."""
    embed = discord.Embed(
        title="🆘 Assistance Requested",
        description=(
            f"{interaction.user.mention} has requested additional help. "
            "Please wait for a Soaper to assist you."
        ),
        color=discord.Color.yellow(),
    )
    embed.set_footer(
        text="Describe in detail what's happening and please include error codes if possible."
    )
    await interaction.response.send_message(
        content=f"<@&{SOAPER_ROLE_ID}>",
        embed=embed,
        allowed_mentions=discord.AllowedMentions(roles=True),
    )


def _support_info_channel() -> str:
    """#3ds-support-info as a link if its ID is in constants.py, otherwise as text."""
    channel_id = getattr(constants, "SUPPORT_INFO_CHANNEL_ID", None)
    return f"<#{channel_id}>" if channel_id else "#3ds-support-info"


class NotListedView(discord.ui.View):
    """Asked after "My option is not listed here": only SOAP-related questions get a Soaper ping."""

    def __init__(self):
        super().__init__(timeout=None)

    async def _disable(self, interaction: discord.Interaction):
        for item in self.children:
            item.disabled = True
        await interaction.message.edit(view=self)

    @discord.ui.button(label="Yes", style=discord.ButtonStyle.success, emoji="✅", custom_id="not_listed_yes")
    async def yes_button(self, button: discord.ui.Button, interaction: discord.Interaction):
        await _request_soaper(interaction)
        await self._disable(interaction)

    @discord.ui.button(label="No", style=discord.ButtonStyle.secondary, emoji="❌", custom_id="not_listed_no")
    async def no_button(self, button: discord.ui.Button, interaction: discord.Interaction):
        embed = discord.Embed(
            title="🧭 We Can't Help With That Here",
            description=(
                "We only help with SOAP transfers, NNID transfers, the eShop and Pokémon Bank.\n\n"
                f"For anything else, please look for help elsewhere. See {_support_info_channel()} for ideas."
            ),
            color=discord.Color.blue(),
        )
        await interaction.response.send_message(embed=embed)
        await self._disable(interaction)


class ErrorResolutionView(discord.ui.View):
    """View with buttons to confirm if error was resolved"""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Yes, my issue is resolved",
        style=discord.ButtonStyle.success,
        emoji="✅",
        custom_id="error_resolved_yes",
    )
    async def resolved_button(
        self, button: discord.ui.Button, interaction: discord.Interaction
    ):
        """Handle when user confirms issue is resolved"""
        # Disable all buttons
        for item in self.children:
            item.disabled = True

        await interaction.response.edit_message(view=self)

    @discord.ui.button(
        label="No, I still need help",
        style=discord.ButtonStyle.danger,
        emoji="❕",
        custom_id="error_resolved_no",
    )
    async def not_resolved_button(
        self, button: discord.ui.Button, interaction: discord.Interaction
    ):
        """Handle when user still needs help"""
        # Disable all buttons
        for item in self.children:
            item.disabled = True

        await interaction.response.edit_message(view=self)

        # Show SOAP helper again
        embed = discord.Embed(
            title="🔍 SOAP Helper",
            description=(
                "Select the issue you're having from the dropdown below.\n\n"
                "If you can't find what you're looking for, select **My option is not listed here** to request assistance from a Soaper."
            ),
            color=discord.Color.red(),
        )
        embed.set_footer(text="Select an option from the dropdown menu below.")
        view = SoapHelperView()
        await interaction.followup.send(embed=embed, view=view)


class EshopResolutionView(discord.ui.View):
    """View shown after helping a user who reported eShop not working."""

    def __init__(self, channel_id=None):
        super().__init__(timeout=None)
        self.channel_id = channel_id

    @discord.ui.button(
        label="Yes, it works now!",
        style=discord.ButtonStyle.success,
        emoji="✅",
        custom_id="eshop_resolution_yes",
    )
    async def eshop_works_button(
        self, button: discord.ui.Button, interaction: discord.Interaction
    ):
        """eShop is working - show the completion follow-up flow"""
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(view=self)

        from soap_automation import CompletionFollowUpView

        channel_id = self.channel_id or interaction.channel_id
        completion_embed = discord.Embed(
            title="❔ Do you have any further questions?",
            description=(
                "Services such as Pokémon Bank, Nintendo Network IDs, System Transfers, "
                "and the Nintendo eShop should now be working. You'll also be able to create "
                "a new Nintendo Network ID for your new region.\n\n"
                "**Please click one of the buttons below.**"
            ),
            color=discord.Color.blurple(),
        )
        completion_embed.set_footer(
            text=(
                f"Otherwise, this channel will automatically close in "
                f"{SOAP_COMPLETION_AUTO_CLOSE_MINUTES} minutes."
            )
        )

        view = CompletionFollowUpView(
            channel_id=channel_id,
            show_close_button=True,
            bot=interaction.client,
            guild=interaction.guild,
        )
        await interaction.followup.send(embed=completion_embed, view=view)

    @discord.ui.button(
        label="No, I still need help",
        style=discord.ButtonStyle.danger,
        emoji="❕",
        custom_id="eshop_resolution_no",
    )
    async def eshop_still_broken_button(
        self, button: discord.ui.Button, interaction: discord.Interaction
    ):
        """eShop still not working - show helper again"""
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(view=self)

        embed = discord.Embed(
            title="🔍 SOAP Helper",
            description=(
                "Let's try again. Select the issue you're having from the dropdown below.\n\n"
                "If you can't find what you're looking for, select **My option is not listed here** "
                "to request assistance from a Soaper."
            ),
            color=discord.Color.red(),
        )
        embed.set_footer(text="Select an option from the dropdown menu below")
        view = SoapHelperView(context="eshop_issue")
        await interaction.followup.send(embed=embed, view=view)


class IssueResolutionView(discord.ui.View):
    """View shown after helping a user who had other questions."""

    def __init__(self, channel_id=None):
        super().__init__(timeout=None)
        self.channel_id = channel_id

    @discord.ui.button(
        label="Yes, close the channel",
        style=discord.ButtonStyle.success,
        emoji="👋",
        custom_id="issue_resolution_close",
    )
    async def close_channel_button(
        self, button: discord.ui.Button, interaction: discord.Interaction
    ):
        """Issue resolved - close the channel"""
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(view=self)

        channel = None
        if self.channel_id:
            channel = interaction.guild.get_channel(self.channel_id)
        if not channel:
            channel = interaction.channel

        if not channel:
            await interaction.followup.send("Channel not found.", ephemeral=True)
            return

        soap_cog = interaction.client.get_cog("SoapCog")
        if soap_cog:
            try:
                await soap_cog.deletesoap(channel, interaction)
            except Exception:
                pass
        else:
            await interaction.followup.send("Couldn't close this channel. Please let a Soaper know.", ephemeral=True)

    @discord.ui.button(
        label="No, I still need help",
        style=discord.ButtonStyle.danger,
        emoji="❕",
        custom_id="issue_resolution_no",
    )
    async def still_need_help_button(
        self, button: discord.ui.Button, interaction: discord.Interaction
    ):
        """Issue not resolved - show helper again"""
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(view=self)

        embed = discord.Embed(
            title="🔍 SOAP Helper",
            description=(
                "Let's try again. Select the issue you're having from the dropdown below.\n\n"
                "If you can't find what you're looking for, select **My option is not listed here** "
                "to request assistance from a Soaper."
            ),
            color=discord.Color.red(),
        )
        embed.set_footer(text="Select an option from the dropdown menu below.")
        view = SoapHelperView(context="other_questions")
        await interaction.followup.send(embed=embed, view=view)


SOAP_DONE_TITLE = "🎉 SOAP Transfer Complete"
# Errors that a Soaper fixes when they come after a finished SOAP: (title, why, case note)
AFTER_SOAP_ERRORS = {
    "007-2001": (
        "🔁 {code} After Your SOAP",
        "This usually happens when the eShop is opened before the region settings are changed. "
        "A Soaper will need to run your SOAP again.",
        "Got {code} after the SOAP was completed",
    ),
    "022-2511": (
        "🆔 {code} After Your SOAP",
        "Some consoles ask for a system update when an NNID from another region is linked to them. "
        "A Soaper will check this with you.",
        "Got {code} after the SOAP was completed (check for an NNID from another region)",
    ),
}


# Korean firmware asks for a system update while an NNID from another region is on the console, even if it's up to date
KOREAN_UPDATE_CODE = "022-2511"
KOREAN_UPDATE_ERROR = {
    "title": "System Update Required (Korean Console)",
    "description": (
        "Consoles set to Korea show this error when they have a Nintendo Network ID from another region on them, "
        "even if they're already up to date."
    ),
    "steps": [
        "Open **System Settings** → **Other Settings** → **System Update** and install the update if there is one.",
        "If the error is still there, [make a new NAND backup](<https://3ds.hacks.guide/godmode9-usage.html"
        "#creating-a-nand-backup>) and save it somewhere safe.",
        "Use GodMode9 to [remove your NNID](<https://3ds.hacks.guide/godmode9-usage.html"
        "#removing-an-nnid-without-formatting-your-console>) without having to format your console.",
        "Try opening the eShop again.",
    ],
}


def _needs_korean_fix(channel, error_code: str) -> bool:
    """Whether to give the helpee the Korean firmware fix: they said they changed to Korea, and haven't been given it
    already. If it comes back after that, a Soaper takes over."""
    if error_code != KOREAN_UPDATE_CODE:
        return False
    notes = case_notes(channel)
    return any(note.startswith(CHANGED_TO_KOREA_NOTE) for note in notes) and not any(
        KOREAN_UPDATE_ERROR["title"] in note for note in notes
    )


async def _soap_done(channel) -> bool:
    """Whether this channel already got a SOAP completion message."""
    try:
        async for message in channel.history(limit=200):
            if message.author.bot and message.embeds and message.embeds[0].title == SOAP_DONE_TITLE:
                return True
    except (discord.HTTPException, AttributeError):
        pass
    return False


async def _send_after_soap_error(interaction: discord.Interaction, error_code: str, target_message=None):
    """The helpee got an error after their SOAP that a Soaper has to fix, so ping one."""
    title, why, note = AFTER_SOAP_ERRORS[error_code]
    add_case_note(interaction.channel, note.format(code=error_code))
    embed = discord.Embed(
        title=title.format(code=error_code),
        description=f"{why}\n\nPlease wait here for a Soaper.",
        color=discord.Color.yellow(),
    )
    await interaction.response.send_message(
        content=f"<@&{SOAPER_ROLE_ID}>",
        embed=embed,
        allowed_mentions=discord.AllowedMentions(roles=True),
    )
    if target_message is not None:
        try:
            await target_message.edit(view=None)
        except discord.HTTPException:
            pass


class ErrorCodeModal(discord.ui.Modal):
    """Modal for submitting error codes"""

    def __init__(self, context=None):
        super().__init__(title="🆘 Error Code Help")
        self.context = context

        # Create text inputs using the proper pycord syntax
        self.error_code_input = discord.ui.InputText(
            label="What is the error code displayed?",
            placeholder="001-1001",
            required=True,
            max_length=10,
        )
        self.add_item(self.error_code_input)

    def _get_followup_embed_and_view(self, interaction: discord.Interaction):
        """Get the context-aware follow-up embed and view."""
        if self.context == "eshop_issue":
            embed = discord.Embed(
                title="❓ Does the eShop work now?",
                description="After following the steps in the message above, please let us know if this resolved your issue.",
                color=discord.Color.red(),
            )
            view = EshopResolutionView(channel_id=interaction.channel_id)
            return embed, view
        elif self.context == "other_questions":
            embed = discord.Embed(
                title="❓ Was your issue/question resolved?",
                description="After reviewing the instructions/explanation in the message above, please let us know if this resolved your issue.",
                color=discord.Color.red(),
            )
            view = IssueResolutionView(channel_id=interaction.channel_id)
            return embed, view
        return None, None

    async def callback(self, interaction: discord.Interaction):
        """Handle modal submission"""
        error_code = self.error_code_input.value.strip()

        # Validate basic format XXX-XXXX (three digits, dash, four digits)
        if not re.fullmatch(r"\d{3}-\d{4}", error_code):
            add_case_note(
                interaction.channel,
                f"Entered an error code in the wrong format: `{safe_note_text(error_code, 20)}`",
            )
            invalid_embed = discord.Embed(
                title="🆘 Invalid Error Code Format",
                description=(
                    f"{interaction.user.mention}, error codes are in the format **XXX-XXXX**.\n\n"
                    "Please double-check the error screen on your 3DS. The code is shown at the top as:\n"
                    "**Error Code: XXX-XXXX**.\n\n"
                    "If there's no error code on screen, press **There is no error code**. For anything else, press **I need something else**."
                ),
                color=discord.Color.orange(),
            )
            invalid_embed.set_image(
                url="https://hacksguidewiki.sfo3.digitaloceanspaces.com/hacksguidewiki/3DS_error_code.jpg"
            )

            target_message = getattr(self, "target_message", None)
            view = InvalidErrorCodeView(
                target_message=target_message, context=self.context
            )

            if target_message is not None:
                # Edit the existing awaiting message
                try:
                    await interaction.response.defer()
                except Exception:
                    pass
                try:
                    await target_message.edit(embed=invalid_embed, view=view)
                except Exception:
                    # If editing fails, fall back to sending a new message
                    await interaction.followup.send(embed=invalid_embed, view=view)
            else:
                # No known target message; send a fresh one
                await interaction.response.send_message(embed=invalid_embed, view=view)
            return

        # Load error definition from database
        error_info = _load_error_info(error_code)
        # In the background, so a slow database never holds up the answer to the helpee
        records.in_background(records.record_error_report(
            error_code, bool(error_info) or error_code in AFTER_SOAP_ERRORS, interaction.user.id, interaction.channel
        ))

        if error_code in AFTER_SOAP_ERRORS and await _soap_done(interaction.channel):
            if _needs_korean_fix(interaction.channel, error_code):
                error_info = KOREAN_UPDATE_ERROR
            else:
                await _send_after_soap_error(interaction, error_code, getattr(self, "target_message", None))
                return

        if error_info:
            add_case_note(interaction.channel, f"Reported error code `{error_code}` ({error_info['title']})")
            steps_text = _format_steps(error_info["steps"])

            embed = discord.Embed(
                title=f"{error_code} - {error_info['title']}",
                description=(
                    f"{error_info['description']}\n\n"
                    f"**Steps to resolve:**\n{steps_text}"
                ),
                color=discord.Color.blue(),
            )

            embed.set_footer(
                text="Try these steps and let us know if the issue is resolved."
            )

            target_message = getattr(self, "target_message", None)

            followup_embed, followup_view = self._get_followup_embed_and_view(
                interaction
            )

            if target_message is not None:
                # Edit the original 'Awaiting' message with the resolution embed
                try:
                    await target_message.edit(content=None, embed=embed, view=None)
                except Exception:
                    # Fallback to normal behavior if editing fails
                    await interaction.response.send_message(embed=embed)
                    if followup_embed and followup_view:
                        await interaction.followup.send(
                            embed=followup_embed, view=followup_view
                        )
                else:
                    # Use the modal response for the follow-up question
                    if followup_embed and followup_view:
                        await interaction.response.send_message(
                            embed=followup_embed, view=followup_view
                        )
                    else:
                        await interaction.response.defer()
            else:
                # No target message, behave like the original flow
                await interaction.response.send_message(embed=embed)
                if followup_embed and followup_view:
                    await interaction.followup.send(
                        embed=followup_embed, view=followup_view
                    )
        else:
            # Error code not found in our database
            add_case_note(interaction.channel, f"Reported error code `{error_code}`, which isn't in our database")
            unknown_embed = discord.Embed(
                title="🆘 Unknown Error Code",
                description=(
                    f"{interaction.user.mention} is reporting experiencing an error that is not in our database.\n\n"
                    f"**Error Code:** `{error_code}`\n\n"
                ),
                color=discord.Color.orange(),
            )
            unknown_embed.set_footer(text="Please wait for a Soaper to assist you.")

            # Delete the old awaiting/invalid message
            target_message = getattr(self, "target_message", None)
            if target_message is not None:
                try:
                    await target_message.delete()
                except Exception:
                    pass

            # Ensure the modal interaction is acknowledged
            if not interaction.response.is_done():
                try:
                    await interaction.response.defer(ephemeral=True)
                except Exception:
                    pass

            soaper_ping = f"<@&{SOAPER_ROLE_ID}>"
            await interaction.channel.send(
                content=soaper_ping,
                embed=unknown_embed,
                allowed_mentions=discord.AllowedMentions(roles=True),
            )


async def _request_help_without_code(view: discord.ui.View, interaction: discord.Interaction):
    """The helpee has no error code to enter, so disable the buttons and ping Soapers."""
    add_case_note(interaction.channel, "Said there is no error code for their issue")
    for child in view.children:
        child.disabled = True
    try:
        await interaction.response.edit_message(view=view)
    except Exception:
        await interaction.response.defer()

    soaper_ping = f"<@&{SOAPER_ROLE_ID}>"
    embed = discord.Embed(
        title="🆘 Assistance Requested",
        description=(
            f"{interaction.user.mention} doesn't have an error code. "
            "Please wait for a Soaper to assist you."
        ),
        color=discord.Color.yellow(),
    )
    embed.set_footer(text="Describe in detail what's happening.")
    await interaction.followup.send(
        content=soaper_ping,
        embed=embed,
        allowed_mentions=discord.AllowedMentions(roles=True),
    )


class AwaitingErrorCodeView(discord.ui.View):
    """View that provides a button to open the error code modal."""

    def __init__(self, context=None):
        super().__init__(timeout=None)
        self.context = context
        # Encode context in custom_id so it persists after bot restart
        ctx_suffix = context or ""

        # Dynamically create buttons with context-encoded custom_ids
        enter_button = discord.ui.Button(
            label="🔢 Enter error code",
            style=discord.ButtonStyle.primary,
            custom_id=f"error_code_input_button:{ctx_suffix}",
        )
        enter_button.callback = self._input_error_callback
        self.add_item(enter_button)

        no_code_button = discord.ui.Button(
            label="🚫 There is no error code",
            style=discord.ButtonStyle.secondary,
            custom_id=f"awaiting_error_none:{ctx_suffix}",
        )
        no_code_button.callback = self._no_error_code_callback
        self.add_item(no_code_button)

        something_else_button = discord.ui.Button(
            label="⚠️ I need something else",
            style=discord.ButtonStyle.danger,
            custom_id=f"awaiting_error_no_code:{ctx_suffix}",
        )
        something_else_button.callback = self._no_code_callback
        self.add_item(something_else_button)

    async def _input_error_callback(self, interaction: discord.Interaction):
        """Open the error code modal, tied to this awaiting message."""
        # Extract context from custom_id if self.context is None (after bot restart)
        context = self.context
        if context is None:
            custom_id = interaction.custom_id
            if ":" in custom_id:
                ctx_suffix = custom_id.split(":", 1)[1]
                context = ctx_suffix if ctx_suffix else None

        modal = ErrorCodeModal(context=context)
        modal.target_message = interaction.message
        await interaction.response.send_modal(modal)

    async def _no_error_code_callback(self, interaction: discord.Interaction):
        """No error code on the console, so ask a Soaper for help."""
        await _request_help_without_code(self, interaction)

    async def _no_code_callback(self, interaction: discord.Interaction):
        """User doesn't have / want to enter an error code – go back to SOAP helper."""
        # Extract context from custom_id if self.context is None (after bot restart)
        context = self.context
        if context is None:
            custom_id = interaction.custom_id
            if ":" in custom_id:
                ctx_suffix = custom_id.split(":", 1)[1]
                context = ctx_suffix if ctx_suffix else None

        # Disable buttons on the original awaiting message
        for child in self.children:
            child.disabled = True

        try:
            if interaction.response.is_done():
                await interaction.message.edit(view=self)
            else:
                await interaction.response.edit_message(view=self)
        except Exception:
            pass

        embed = discord.Embed(
            title="🔍 SOAP Helper",
            description=(
                "Select the issue you're having from the dropdown below.\n\n"
                "If you can't find what you're looking for, select **My option is not listed here** "
                "to request assistance from a Soaper."
            ),
            color=discord.Color.red(),
        )
        embed.set_footer(text="Select an option from the dropdown menu below.")
        view = SoapHelperView(context=context)
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, view=view)
        else:
            await interaction.response.send_message(embed=embed, view=view)


class InvalidErrorCodeView(discord.ui.View):
    """Shown when the user enters an incorrectly-formatted error code."""

    def __init__(self, target_message: discord.Message | None, context=None):
        super().__init__(timeout=None)
        self.target_message = target_message
        self.context = context
        # Encode context in custom_id so it persists after bot restart
        ctx_suffix = context or ""

        # Dynamically create buttons with context-encoded custom_ids
        reenter_button = discord.ui.Button(
            label="🔢 Enter error code",
            style=discord.ButtonStyle.primary,
            custom_id=f"invalid_error_reenter:{ctx_suffix}",
        )
        reenter_button.callback = self._reenter_callback
        self.add_item(reenter_button)

        no_code_button = discord.ui.Button(
            label="🚫 There is no error code",
            style=discord.ButtonStyle.secondary,
            custom_id=f"invalid_error_none:{ctx_suffix}",
        )
        no_code_button.callback = self._no_error_code_callback
        self.add_item(no_code_button)

        something_else_button = discord.ui.Button(
            label="⚠️ I need something else",
            style=discord.ButtonStyle.danger,
            custom_id=f"invalid_error_no_code:{ctx_suffix}",
        )
        something_else_button.callback = self._no_code_callback
        self.add_item(something_else_button)

    async def _reenter_callback(self, interaction: discord.Interaction):
        """Re-open the error code modal."""
        # Extract context from custom_id if self.context is None (after bot restart)
        context = self.context
        if context is None:
            custom_id = interaction.custom_id
            if ":" in custom_id:
                ctx_suffix = custom_id.split(":", 1)[1]
                context = ctx_suffix if ctx_suffix else None

        modal = ErrorCodeModal(context=context)
        if self.target_message is not None:
            modal.target_message = self.target_message
        await interaction.response.send_modal(modal)

    async def _no_error_code_callback(self, interaction: discord.Interaction):
        """No error code on the console, so ask a Soaper for help."""
        await _request_help_without_code(self, interaction)

    async def _no_code_callback(self, interaction: discord.Interaction):
        """Return the user to the main SOAP helper menu."""
        # Extract context from custom_id if self.context is None (after bot restart)
        context = self.context
        if context is None:
            custom_id = interaction.custom_id
            if ":" in custom_id:
                ctx_suffix = custom_id.split(":", 1)[1]
                context = ctx_suffix if ctx_suffix else None

        # First disable these buttons on the original message
        for child in self.children:
            child.disabled = True

        try:
            if interaction.response.is_done():
                await interaction.message.edit(view=self)
            else:
                await interaction.response.edit_message(view=self)
        except Exception:
            pass

        embed = discord.Embed(
            title="🔍 SOAP Helper",
            description=(
                "Select the issue you're having from the dropdown below.\n\n"
                "If you can't find what you're looking for, select **My option is not listed here** "
                "to request assistance from a Soaper."
            ),
            color=discord.Color.red(),
        )
        embed.set_footer(text="Select an option from the dropdown menu below.")
        view = SoapHelperView(context=context)
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, view=view)
        else:
            await interaction.response.send_message(embed=embed, view=view)


class SoapHelperDropdown(discord.ui.Select):
    """Dropdown menu for common SOAP questions"""

    def __init__(self, context: str | None = None):
        """
        Initialize the dropdown.

        Args:
            context: The context this helper was triggered from:
                - "eshop_issue": User clicked "No, eShop doesn't work" in automation
                - "other_questions": User clicked "I have more questions" in automation
                - None: Standalone /soaphelp command (no follow-up)
        """
        self.context = context
        # Encode context in custom_id so it persists after bot restart
        ctx_suffix = context or ""
        options = [
            discord.SelectOption(
                label="The eShop still doesn't work",
                description="Getting an error when opening the eShop",
                emoji="🛒",
                value="eshop_not_working",
            ),
            discord.SelectOption(
                label="Pokémon Bank still doesn't work",
                description="Getting an error when opening Pokémon Bank",
                emoji="📦",
                value="pokemon_bank_not_working",
            ),
            discord.SelectOption(
                label="Switching from Pretendo to Nintendo Network?",
                description="Information regarding using Nimbus",
                emoji="🌐",
                value="pretendo_switch",
            ),
            discord.SelectOption(
                label="Where's my serial number?",
                description="How to quickly find your serial number",
                emoji="📂",
                value="serial_number",
            ),
            discord.SelectOption(
                label="What is a SOAP lottery?",
                description="Info regarding lottery SOAPs",
                emoji="🎉",
                value="region_settings",
            ),
            discord.SelectOption(
                label="When can I system transfer?",
                description="Info regarding the seven day cooldown",
                emoji="⏳",
                value="nand_backup",
            ),
            discord.SelectOption(
                label="Do I have to do anything else?",
                description="Additional steps after the SOAP transfer",
                emoji="❔",
                value="additional_steps",
            ),
            discord.SelectOption(
                label="Can I request another SOAP?",
                description="How to get another SOAP transfer",
                emoji="🧼",
                value="another_soap",
            ),
            discord.SelectOption(
                label="Will I ever need to redo a SOAP transfer?",
                description="When you might need another SOAP",
                emoji="🔄",
                value="redo_soap",
            ),
            discord.SelectOption(
                label="My option is not listed here",
                description="Request additional assistance from a Soaper",
                emoji="🆘",
                value="need_help",
            ),
        ]
        super().__init__(
            placeholder="Select a topic to get help...",
            min_values=1,
            max_values=1,
            options=options,
            custom_id=f"soap_helper_dropdown:{ctx_suffix}",
        )

    async def callback(self, interaction: discord.Interaction):
        """Handle dropdown selection"""
        value = self.values[0]

        # Extract context from custom_id if self.context is None (after bot restart)
        context = self.context
        if context is None:
            custom_id = self.custom_id
            if ":" in custom_id:
                ctx_suffix = custom_id.split(":", 1)[1]
                context = ctx_suffix if ctx_suffix else None

        # Disable the dropdown after use to prevent spam
        if self.view is not None:
            for child in self.view.children:
                if isinstance(child, discord.ui.Select):
                    child.disabled = True
            try:
                await interaction.message.edit(view=self.view)
            except Exception:
                pass

        # Create response embed based on selection
        if value in ("eshop_not_working", "pokemon_bank_not_working"):
            # Shared flow for both eShop and Pokémon Bank error-code paths
            awaiting_emoji = discord.utils.get(
                interaction.guild.emojis, id=AWAITING_EMOTE_ID
            )
            title_prefix = f"{awaiting_emoji} " if awaiting_emoji else ""
            awaiting_embed = discord.Embed(
                title=f"{title_prefix}Awaiting Error Code",
                description=(
                    f"{interaction.user.mention}, enter the code shown on your console in the form that just opened.\n"
                    "If you closed it by accident, you can click **Enter error code** below to reopen it."
                ),
                color=discord.Color.orange(),
            )
            awaiting_msg = await interaction.channel.send(
                embed=awaiting_embed,
                view=AwaitingErrorCodeView(context=context),
            )

            modal = ErrorCodeModal(context=context)
            modal.target_message = awaiting_msg
            await interaction.response.send_modal(modal)
            return

        elif value == "pretendo_switch":
            embed = discord.Embed(
                title="🌐 Switching Between Pretendo and Nintendo Network",
                description=(
                    "If you're using Pretendo and need to access Nintendo services:\n\n"
                    "**1.** Open the **Nimbus** app on your 3DS.\n"
                    "**2.** Select **Nintendo**.\n"
                    "**3.** Your console will reboot.\n"
                    "**4.** You can now access Nintendo services like the eShop.\n\n"
                    "To switch back to Pretendo, use Nimbus again and select **Pretendo**."
                ),
                color=discord.Color.blue(),
            )
            embed.set_footer(text="You'll need to reboot each time you switch.")

        elif value == "serial_number":
            embed = discord.Embed(
                title="📂 Finding Your Serial Number",
                description=(
                    "Follow these instructions to find your console's serial number.\n\n"
                    "**To find your console's serial number:**\n"
                    "- Hold START while powering on your console. This will boot you into GodMode9.\n"
                    "- Go to `[2:] SYSNAND TWLN` → `sys` → `log` → `inspect.log`\n"
                    "- Select `Open in Textviewer` or `Open in Text Editor`.\n\n"
                    "The correct serial number (two or three-letter prefix followed by eight numbers) should be in the file."
                ),
                color=discord.Color.blue(),
            )
            embed.set_footer(text="You may also send us a picture if you're unsure.")

        elif value == "region_settings":  # "What is a SOAP lottery?"
            embed = discord.Embed(
                title="❓ What is a SOAP Lottery?",
                description=(
                    "A **SOAP lottery** occurs when your SOAP transfer doesn't require a system transfer to complete.\n\n"
                    "**Normal SOAP:**\n"
                    "Most SOAP transfers require a system transfer from a donor console, which means you'll need to "
                    "wait **7 days** before you can do another system transfer from your old console to this one.\n\n"
                    "**SOAP Lottery:**\n"
                    "If you win the SOAP lottery, no system transfer was needed! This means:\n"
                    "• You can do a system transfer from another 3DS right away if you want\n"
                    "• No waiting period required\n"
                    "• Your SOAP transfer completed successfully without needing a donor console\n\n"
                    "You'll know if you won the lottery because the completion message will mention it!"
                ),
                color=discord.Color.green(),
            )
            embed.set_footer(
                text="Winning the lottery is random and depends on your console's state."
            )

        elif value == "nand_backup":  # "Do I have to wait 7 days?"
            embed = discord.Embed(
                title="⏳ Post-SOAP System Transfer",
                description=(
                    "If you don't want to system transfer to or from another 3DS, you're free to use your newly SOAPed console as normal. If you do want to system transfer:\n\n"
                    "**After a normal SOAP transfer:**\n"
                    "If a system transfer was required for your SOAP, you must wait **7 days** before "
                    "you can do another system transfer from another 3DS to this console or vice versa.\n\n"
                    "**After a SOAP lottery:**\n"
                    "If you won the SOAP lottery (SOAP complete message was yellow), you can do a system "
                    "transfer *right away* - no waiting required.\n\n"
                    "Use `/cooldown` to see exactly when your console is ready.\n\n"
                    "**To perform a system transfer:**\n"
                    "Use the System Transfer feature in System Settings → Other Settings → System Transfer. Make sure both consoles are "
                    "charged and connected to Wi-Fi."
                ),
                color=discord.Color.blue(),
            )
            embed.set_footer(
                text="Again, if you don't want to system transfer from your old console to this one, you're free to use your console as normal."
            )

        elif value == "additional_steps":
            embed = discord.Embed(
                title="🔍 Post-SOAP Transfer",
                description=(
                    "If eShop is working and you don't want to system transfer to/from a different console (moving game/save data between two consoles), you are done.\n\n"
                    "If you want to system transfer to/from a different console (moving game/save data between two consoles), you must wait 7 days before doing so. The only exception is if you won the SOAP lottery, which you would have already been told about in the SOAP completion message.\n\n"
                    "If you want to use your console as normal, you can do so."
                ),
                color=discord.Color.blue(),
            )

        elif value == "another_soap":
            embed = discord.Embed(
                title="🧼 Can I request a SOAP for another 3DS?",
                description=(
                    "Yes, you can request SOAPs for more than one of your own consoles. Please don't request SOAPs for other people; "
                    "ask your friends to request their own.\n\n"
                    "You may **not** request SOAPs for consoles you plan to sell. Tell your buyers to request their own. "
                    "If we find out you did, you will be blacklisted from requesting SOAPs.\n\n"
                    "To request another SOAP, finish this one first, then make a new request in <#1427093890787315913>."
                ),
                color=discord.Color.blue(),
            )

        elif value == "redo_soap":
            embed = discord.Embed(
                title="🔄 Will I ever need to redo a SOAP Transfer?",
                description=(
                    "In most cases, **no**, a SOAP transfer is a one-time process. Once completed, your region-changed console "
                    "should continue to work normally with the eShop, Pokémon Bank, NNID, and other services.\n\n"
                    "You would only need a SOAP if you region change the same console again.\n"
                ),
                color=discord.Color.blue(),
            )

        elif value == "need_help":
            embed = discord.Embed(
                title="❔ Is It About a Transfer?",
                description=(
                    f"{interaction.user.mention}, is your question about a SOAP transfer, an NNID transfer, "
                    "the eShop or Pokémon Bank?"
                ),
                color=discord.Color.yellow(),
            )
            await interaction.response.send_message(embed=embed, view=NotListedView())
            return

        # Send response
        await interaction.response.send_message(embed=embed)

        # Send context-aware follow-up (or none for standalone /soaphelp)
        if context == "eshop_issue":
            followup_embed = discord.Embed(
                title="❓ Does the eShop work now?",
                description=f"{interaction.user.mention}, please let us know if this resolved your issue.",
                color=discord.Color.red(),
            )
            view = EshopResolutionView(channel_id=interaction.channel_id)
            await interaction.followup.send(embed=followup_embed, view=view)
        elif context == "other_questions":
            followup_embed = discord.Embed(
                title="❓ Is your issue resolved?",
                description=f"{interaction.user.mention}, please let us know if this resolved your issue.",
                color=discord.Color.red(),
            )
            view = IssueResolutionView(channel_id=interaction.channel_id)
            await interaction.followup.send(embed=followup_embed, view=view)
        # No follow-up for standalone /soaphelp (context=None)


class SoapHelperView(discord.ui.View):
    """View containing the SOAP helper dropdown"""

    def __init__(self, context: str | None = None):
        """
        Initialize the view.

        Args:
            context: The context this helper was triggered from:
                - "eshop_issue": User clicked "No, eShop doesn't work" in automation
                - "other_questions": User clicked "I have more questions" in automation
                - None: Standalone /soaphelp command (no follow-up)
        """
        super().__init__(timeout=None)
        self.context = context
        self.add_item(SoapHelperDropdown(context=context))


class SoapHelperCog(commands.Cog):
    def __init__(self, bot: discord.Bot):
        self.bot = bot

    @command_with_perms(
        name="soaphelp",
        aliases=["soaphelper", "helpsoap"],
        help="Shows a dropdown menu with common SOAP questions and answers",
    )
    async def soaphelp(self, ctx):
        """Send the SOAP helper embed with dropdown"""
        embed = discord.Embed(
            title="🔍 SOAP Helper",
            description=(
                "Select the issue you're having from the dropdown below.\n\n"
                "If you can't find what you're looking for, select **My option is not listed here** to request assistance from a Soaper."
            ),
            color=discord.Color.red(),
        )
        embed.set_footer(text="Select an option from the dropdown menu below.")

        view = SoapHelperView()
        await ctx.respond(embed=embed, view=view)

    @command_with_perms(
        name="error",
        aliases=["err"],
        help="Look up a 3DS error code from the common error code list",
    )
    async def error_lookup(self, ctx, code: str):
        """Lookup a common error code and display its info."""
        raw = code.strip().upper()
        # Normalize plain 7-digit codes into XXX-XXXX
        if re.fullmatch(r"\d{3}-\d{4}", raw) is None:
            if re.fullmatch(r"\d{7}", raw):
                raw = f"{raw[:3]}-{raw[3:]}"

        error_info = _load_error_info(raw)

        if not error_info:
            embed = discord.Embed(
                title="Unknown Error Code",
                description=(
                    f"`{raw}` is not a registered error code in our database.\n\n"
                    "Make sure you entered the code in the format **XXX-XXXX** "
                    "and that it's a 3DS eShop / network / Pokémon Bank error.\n"
                    "If you're sure it's correct, please ask a Soaper for help."
                ),
                color=discord.Color.orange(),
            )
            await ctx.respond(embed=embed)
            return

        steps_text = _format_steps(error_info["steps"])

        embed = discord.Embed(
            title=f"{raw} - {error_info['title']}",
            description=(
                f"{error_info['description']}\n\n**Steps to resolve:**\n{steps_text}"
            ),
            color=discord.Color.blue(),
        )
        await ctx.respond(embed=embed)

    @commands.Cog.listener()
    async def on_ready(self):
        """Register persistent views on bot startup"""
        # Register views for all possible context values
        contexts = [None, "eshop_issue", "other_questions"]
        for ctx in contexts:
            self.bot.add_view(SoapHelperView(context=ctx))
            self.bot.add_view(AwaitingErrorCodeView(context=ctx))
            self.bot.add_view(InvalidErrorCodeView(target_message=None, context=ctx))

        self.bot.add_view(ErrorResolutionView())
        self.bot.add_view(EshopResolutionView())
        self.bot.add_view(IssueResolutionView())
        self.bot.add_view(NotListedView())


def setup(bot):
    bot.add_cog(SoapHelperCog(bot))
