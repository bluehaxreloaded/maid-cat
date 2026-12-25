"""The eShop check on soap-queue requests: whether the helpee's console has an eShop account, and which region it's in.

Once a request is posted, Maidy asks Nintendo's servers about the console from its saved essential.exefs, the same
check soap-cat runs at the start of every SOAP, and adds the answer to the request. It only reads: nothing on the
console or its account changes.
"""

import asyncio
import json
import traceback

import discord

from donor_upload import SimpleCtrDevice, json_from_essential
from essential_store import load_essential
from exefs import InvalidEssential, read_essential, serial_from_secinfo
from serial import read_serial, system_region

try:
    from cleaninty.ctr.soap import helpers
    from cleaninty.ctr.soap.manager import CtrSoapManager
except ImportError:
    helpers = None

FIELD = "eShop"
_tasks: set[asyncio.Task] = set()  # kept so the checks aren't garbage collected while they run


def check_eshop(console: str) -> dict:
    """Ask Nintendo's servers about the console's eShop account. Blocks, so run it in a worker thread."""
    device = SimpleCtrDevice(json_string=console)
    soap_device = CtrSoapManager(device, False)
    helpers.CtrSoapCheckRegister(soap_device)
    return {
        "has_account": soap_device.account_status != "U",
        "status": soap_device.account_status,
        "region": soap_device.region,
        "country": soap_device.country,
        "language": soap_device.language,
        "expired": bool(soap_device.register_expired) if soap_device.account_status != "U" else False,
        "console_region": json.loads(console).get("region"),
    }


def eshop_text(result: dict, serial: str | None = None) -> str:
    """The field's text, like "Account in USA (US)". The request already shows the console's region from its serial,
    so the one in the file is only added when it isn't what the serial says."""
    if result["has_account"]:
        text = f"Account in {result['region']}" + (f" ({result['country']})" if result["country"] else "")
        if result["expired"]:
            text += ", registration expired"
    else:
        text = "No eShop account"
    region = {"AUS": "EUR"}.get(result["console_region"], result["console_region"])
    if region and region != system_region(read_serial(serial or "")):
        text += f"\n-# essential.exefs says the console is {result['console_region']}"
    return text


async def add_eshop_check(queue_message: discord.Message, channel_id: int, user_id: int):
    """Check the console's eShop and add what was found to the soap-queue request."""
    if SimpleCtrDevice is None or helpers is None:
        return
    data = load_essential(channel_id, user_id)
    if data is None:
        return
    try:
        console = json_from_essential(data)
        serial = serial_from_secinfo(read_essential(data)["secinfo"])
        text = eshop_text(await asyncio.to_thread(check_eshop, console), serial)
    except InvalidEssential:
        return
    except Exception as e:
        traceback.print_exc()
        text = f"Couldn't check: {str(e)[:150] or type(e).__name__}"
    try:
        # Read it again, so a Soaper's change made while the check ran isn't undone
        message = await queue_message.channel.fetch_message(queue_message.id)
        if not message.embeds:
            return
        embed = message.embeds[0]
        if any(f.name == FIELD for f in embed.fields):
            return
        embed.add_field(name=FIELD, value=text, inline=True)
        await message.edit(embed=embed)
    except discord.HTTPException as e:
        print(f"Could not add the eShop check to soap-queue: {e}")


def start_eshop_check(queue_message: discord.Message | None, channel_id: int, user_id: int):
    if queue_message is None:
        return
    task = asyncio.create_task(add_eshop_check(queue_message, channel_id, user_id))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
