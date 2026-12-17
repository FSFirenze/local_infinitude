# Protocol notes

Credit: all of this was worked out by the Infinitude and InfinitESP projects and their community.

Serial 38400 8N1. Frame: `dst dst_bus src src_bus len pid ext func payload… crc16` (CRC-16/ARC, little endian).
func: `0x0B` read, `0x06` reply, `0x0C` write, `0x15` exception. Register payload: `00 TT RR [data]`.
Addresses: thermostat `0x20`, SAM `0x92`, our read address `0x93`, broadcast `0xF1`.
A write is acknowledged with a bare `[00]` reply.

## Thermostat
* `3B02` (29 B): temps 3..10, humidity 11..18, outdoor 20, byte 22 = stage<<4 | mode (0 heat, 1 cool, 2 auto, 3 eheat, 4 heatpump, 5 off), minutes 26..27.
* `3B03` (150 B): fan 3..10 (0 auto,1 low,2 med,3 high), hold bitmask 11, heat 12..19, cool 20..27, humidity 28..35, timed-hold bitmask 37, hold minutes (u16 BE) 38..53, names 54..
* Zone write: `00 3B 03 [zone-1] 00 [flags]` + the 3B03 image from byte 3. Flags: fan 01, hold 02, heat 04, cool 08, mode 10, timer 80.
* Mode: 3B03 notify with flag 10, then 3B02 write with flag 10 and the mode in byte 22.
* Hold: permanent = flag 02 + bit set; cancel = flag 02 + bit cleared; timed = flags 82 + bit cleared + minutes (15..1425, 15-minute grid).
* Comfort rows `400A + zone-1`: 5 x 7 bytes (home, away, sleep, wake, manual); heat, cool, fan at bytes 0..2.

## Equipment (read-only)
* IDU `0306`: blower rpm bytes 1..2. `0316`: byte0&0F furnace stage (0 off, 1 low, 2 high), bytes 4..5 airflow cfm, byte2&3==2 cooling.
* ODU `0302`/`0303`: type/length/value temperatures and pressure (value/16); `0604` rpm; `0608` frequency (bytes 5..6 / 10 Hz); `060E` stage; `061F` float32 superheat (offset 5) / subcooling (offset 13).
