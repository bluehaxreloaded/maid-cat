import discord
from discord.ext import commands, bridge
from constants import SOAP_USABLE_IDS, NNID_CHANNEL_CATEGORY_ID, NNID_CHANNEL_SUFFIX


def _get_member(ctx) -> discord.Member | None:
    """Extract member from any context type. Returns None if not found."""
    # BridgeContext/ApplicationContext use .author for the invoking member
    if hasattr(ctx, "author") and isinstance(ctx.author, discord.Member):
        return ctx.author
    # Fallback for raw Interaction
    if isinstance(ctx, discord.Interaction) and isinstance(ctx.user, discord.Member):
        return ctx.user
    return None


def _has_role_or_higher(member: discord.Member, role: discord.Role) -> bool:
    """Check if member has the role or a higher-positioned role."""
    return role in member.roles or member.top_role.position > role.position


def can_use(member: discord.Member, min_role: str = "Default", allowed_roles: list[str] | None = None) -> bool:
    """Whether a member has the roles a command needs."""
    if allowed_roles:
        return any(r.name in allowed_roles for r in member.roles)
    if min_role == "Default":
        return True
    role = discord.utils.get(member.guild.roles, name=min_role)
    return role is not None and _has_role_or_higher(member, role)


def can_run(member: discord.Member, command) -> bool:
    """Whether a member has the roles for a command made with command_with_perms (others are open to everyone)."""
    extras = getattr(command, "extras", None) or {}
    return can_use(member, extras.get("min_role", "Default"), extras.get("allowed_roles"))


def missing_role_text(min_role: str = "Default", allowed_roles: list[str] | None = None) -> str:
    if allowed_roles:
        return f"You need the {' or '.join(allowed_roles)} role to use this command."
    return f"You must be {min_role} or higher to use this command."


def command_with_perms(
    *,
    min_role: str = "Default",
    allowed_roles: list[str] | None = None,
    slash: bool = True,
    **kwargs,
):
    """Decorator for bridge/prefix commands with role-based permission checking.
    Use min_role for a single role (or hierarchy). Use allowed_roles for "any of these roles"."""
    if allowed_roles is not None and min_role != "Default":
        raise ValueError("Use either min_role or allowed_roles, not both")

    def check_perms(ctx) -> bool:
        member = _get_member(ctx)
        if member is None:
            raise commands.CheckFailure("This command can only be used in a server.")
        if not can_use(member, min_role, allowed_roles):
            raise commands.CheckFailure(missing_role_text(min_role, allowed_roles))
        return True

    def decorator(func):
        # Copy help to description for slash commands
        cmd_kwargs = dict(kwargs)
        if cmd_kwargs.get("help") and "description" not in cmd_kwargs:
            cmd_kwargs["description"] = cmd_kwargs["help"]

        extras = {"min_role": " or ".join(allowed_roles) if allowed_roles else min_role}
        if allowed_roles:
            extras["allowed_roles"] = list(allowed_roles)

        # Apply the check to the function BEFORE creating the command
        # This ensures it applies to both prefix and slash variants of bridge commands
        checked_func = commands.check(check_perms)(func)

        # Create the command
        if slash:
            cmd = bridge.bridge_command(extras=extras, **cmd_kwargs)(
                checked_func
            )
        else:
            cmd = commands.command(extras=extras, **cmd_kwargs)(
                checked_func
            )

        return cmd

    return decorator


class WrongChannel(commands.CheckFailure):
    def __init__(self, command: str, channel: str):
        super().__init__(f"Cannot use command `{command}` in {channel}!")


def soap_channels_only():  # lock command to SOAP, NNID and dev channels only
    def decorator(func):
        async def soap_chan(ctx):
            """Check that the command is used in an allowed SOAP/NNID/dev channel."""
            category = getattr(ctx.channel, "category", None)
            if category and category.id in SOAP_USABLE_IDS:
                return True
            raise WrongChannel(ctx.command.name, ctx.channel.mention)

        return commands.check(soap_chan)(func)

    return decorator


def nnid_channels_only():
    """Lock command to NNID channels only."""

    def decorator(func):
        async def nnid_chan(ctx):
            category = getattr(ctx.channel, "category", None)
            is_nnid = (
                category
                and category.id == NNID_CHANNEL_CATEGORY_ID
                and getattr(ctx.channel, "name", "").endswith(NNID_CHANNEL_SUFFIX)
            )
            if is_nnid:
                return True
            raise WrongChannel(ctx.command.name, ctx.channel.mention)

        return commands.check(nnid_chan)(func)

    return decorator
