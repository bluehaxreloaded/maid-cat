import discord
import traceback
from log import ErrorLogChannelNotFound, error_log
from discord.ext import commands, bridge
from constants import KEY, SOAP_LOG_ID
from soap import ArchiveView

intent = discord.Intents().default()
intent.message_content = True
intent.members = True
bot = bridge.Bot(command_prefix=".", intents=intent)
bot.load_extension("help")
bot.load_extension("moderation")
bot.load_extension("soap")
bot.load_extension("soap_request")
bot.load_extension("soap_automation")
# bot.load_extension("dynamic_cmds")
bot.load_extension("text_commands")
bot.load_extension("nnid_request")
bot.load_extension("tracker")
bot.load_extension("soap_helper")
bot.load_extension("inactivity")
bot.load_extension("serial")
bot.load_extension("tracking")
bot.load_extension("reference_archive")
bot.load_extension("status")
bot.load_extension("presence")
bot.load_extension("stats")
bot.load_extension("donor_upload")
bot.load_extension("donor_manage")
bot.load_extension("undo_soap")
bot.load_extension("status_board")
bot.load_extension("unknown_errors")
bot.load_extension("support_links")
bot.load_extension("eshop_maintenance")
bot.load_extension("transporter")
bot.load_extension("transfer_wait")
bot.load_extension("console_check")
# After everything they import, since loading a cog that was already imported makes a second copy of it
bot.load_extension("nnid_files")
bot.load_extension("nnid")


@bot.event  # actually show things on error
async def on_command_error(ctx: commands.Context, error: commands.CommandError):
    try:
        if isinstance(error, commands.MissingRequiredArgument):
            await ctx.send(
                f"Error! Missing argument `{error.param.name}` in command `{ctx.command.name}`"
            )
            await ctx.send_help(ctx.command)
        elif isinstance(error, commands.CommandNotFound):
            cmd_mes = ctx.message.content[1:].split()
            if cmd_mes[0] == "help":
                await ctx.send(f"Unknown command `{cmd_mes[1]}`")
        elif isinstance(error, commands.CheckFailure):
            await ctx.send(error)
        else:
            await ctx.send(
                "Something went wrong running that command. Please let a Soaper know."
            )
            await error_log(ctx, error)
    except (
        ErrorLogChannelNotFound
    ) as log_error:  # specific case where error_log() lacks a log to error to
        await ctx.send("Error Log channel not found!")
        original = log_error.original_error
        print(f"{log_error}\n\nTraceback:\n")
        traceback.print_exception(type(original), original, original.__traceback__)
    except Exception as unknown:  # anything else that fails in this event. not sure why this would ever run but here we are
        print("hmm")
        await error_log(ctx, unknown)


@bot.event
async def on_application_command_error(ctx, error: commands.CommandError):
    """Handle errors for slash/bridge commands (application commands)."""
    try:
        if isinstance(error, commands.CheckFailure):
            # Includes WrongChannel and MissingRole coming from checks/decorators
            await ctx.respond(str(error), ephemeral=True)
        else:
            await ctx.respond(
                "Something went wrong running that command. Please let a Soaper know.",
                ephemeral=True,
            )
            # Log to console for debugging; prefix error_log handles prefix commands.
            print(f"Application command error: {error}")
    except Exception as unknown:
        print(f"Error while handling application command error: {unknown}")


@bot.event
async def on_ready():
    print(f"Logged-in as {bot.user}")
    bot.add_view(ArchiveView(0, 0, bot))
    log_channel = bot.get_channel(SOAP_LOG_ID)
    if log_channel:
        embed = discord.Embed(
            title="Ready!",
            description=f"{bot.user.name} has just restarted.",
            color=discord.Color.blue(),
        )
        embed.set_footer(
            text="Button interactions created before the restart might be broken now."
        )
        await log_channel.send(embed=embed)
    else:
        raise ErrorLogChannelNotFound(SOAP_LOG_ID)

    # dynamic_setup = bot.get_cog("DynamicCommandsCog").setup_commands()
    # print(f"Loaded dynamic commands: {dynamic_setup}")


bot.run(KEY)
