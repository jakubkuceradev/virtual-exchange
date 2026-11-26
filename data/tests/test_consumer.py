import asyncio

import msgspec
from data.config import R_SOCKET
from data.log import setup_logging
from data.streams import OrderBookSnapshotStream
from redis.asyncio import Redis


async def run_test_consumer():
    tl = OrderBookSnapshotStream()
    run_task = asyncio.create_task(tl.run())

    redis = Redis(unix_socket_path=R_SOCKET)
    decoder = msgspec.msgpack.Decoder()
    data_field = tl.DATA_FIELD.encode()
    last_id = "$"
    while True:
        resp = await redis.xread({tl.STREAM_KEY: last_id}, count=500, block=5000)
        if not resp:
            continue
        for _stream, entries in resp:
            print(f"Got {len(entries)}:")
            for entry_id, fields in entries:
                print(decoder.decode(fields[data_field]))
                last_id = entry_id


if __name__ == "__main__":
    setup_logging()
    asyncio.run(run_test_consumer())
