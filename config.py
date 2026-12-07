# Board inventory.
#
# Device names are fixed to vesa-lamp1..64 because they are baked into the WSS
# certificate SAN, which the AC boards share with the ESP32-S3-Relay-6CH ones.
# Give AC boards a number range no 6CH board uses. Everything meaningful about
# a board lives here instead of in the name: where it is, and what each relay
# channel drives.
#
# Boards not listed here still work -- they show up with known: false and their
# channels are addressable by number ("1".."2") instead of by alias.

boards:
  vesa-lamp11:
    label: "A라인 1번 스테이션 (AC)"
    channels:
      1: lamp
      2: fan

  vesa-lamp12:
    label: "A라인 2번 스테이션 (AC)"
    channels:
      1: lamp
      2: fan

  vesa-lamp13:
    label: "B라인 1번 스테이션 (AC)"
    channels:
      1: lamp
