"""Keep a channel to only Maidy's own messages, for channels she owns like #bluehax-status and #3ds-support-info."""

import discord

_warned: set[int] = set()  # channels already logged as missing Manage Messages


async def delete_quietly(message: discord.Message) -> bool:
    """Delete a message. False if Maidy isn't allowed to (logged once per channel)."""
    try:
        await message.delete()
    except discord.NotFound:
        pass
    except discord.Forbidden:
        if message.channel.id not in _warned:
            _warned.add(message.channel.id)
            print(f"Maidy can't delete messages in #{message.channel.name}. Give it Manage Messages there.")
        return False
    except discord.HTTPException as e:
        print(f"Could not delete a message in #{message.channel.name}: {e}")
    return True


async def keep_only(channel: discord.TextChannel, keep: set[int], limit: int = 50):
    """Delete every recent message in the channel except the ones in keep."""
    async for message in channel.history(limit=limit):
        if message.id not in keep and not await delete_quietly(message):
            return  # no permission, so don't try the rest
