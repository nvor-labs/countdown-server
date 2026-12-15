"""Long-running processes that fetch what the screens show and write it to Redis.

The bikes map provider runs on the loop in broker/providers/loop.py; see Services in the README. The others (glow,
music, developer, parcel and NRK) are countdown's (nvor-labs/countdown).
"""
