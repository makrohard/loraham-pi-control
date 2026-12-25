"""The access point's actions x states, one table for the Network panel and `lhpc network`: both must answer alike."""

# state -> how the box differs from a PC with an access point that is on and a cable to a network the console lets in
STATES = {
    "on, cable": {},
    "on, nothing else": {"cable": "", "joins": "no"},
    "on, a stored Wi-Fi": {"cable": "", "joins": "yes"},
    "runs, but is switched off": {"on": False, "cable": "", "joins": "no"},
    "waits, cable": {"runs": False},
    "waits, on the only Wi-Fi": {"runs": False, "cable": ""},
    "off, cable": {"on": False, "runs": False},
    "off, on the only Wi-Fi": {"on": False, "runs": False, "cable": ""},
    "no access point": {"made": False},
    "no Wi-Fi card for it": {"made": False, "can_ap": "no"},
    "not allowed": {"allowed": "auth"},
}
GOES, ASKS, DONE, REFUSED = "goes", "asks", "done", "refused"      # ASKS: only after a yes to the red warning
# (state, action, answer, words the answer holds)
ACTIONS = [
    ("on, cable", "on", DONE, "on already"),
    ("on, cable", "start", DONE, "runs already"),
    ("on, cable", "off", GOES, "are cut off"),
    ("on, cable", "remove", GOES, "name and password are deleted"),
    ("on, nothing else", "off", ASKS, "the only way to this box"),
    ("on, nothing else", "remove", ASKS, "the only way to this box"),
    ("on, a stored Wi-Fi", "off", ASKS, "the only way to this box"),
    ("runs, but is switched off", "on", DONE, "The access point is on"),
    ("waits, cable", "on", DONE, "on already and waits"),
    ("waits, cable", "start", GOES, ""),
    ("waits, cable", "off", GOES, ""),
    ("waits, on the only Wi-Fi", "start", ASKS, "the only connection of this box"),
    ("waits, on the only Wi-Fi", "off", GOES, ""),
    ("off, cable", "on", DONE, "starts by itself when no network"),
    ("off, on the only Wi-Fi", "on", DONE, "starts by itself when no network"),
    ("off, cable", "start", GOES, ""),
    ("off, cable", "off", DONE, "off already"),
    ("off, cable", "remove", GOES, "name and password are deleted"),
    ("off, on the only Wi-Fi", "start", ASKS, "the only connection of this box"),
    ("no access point", "off", REFUSED, "not available on this box"),
    ("no access point", "remove", REFUSED, "not available on this box"),
    ("no Wi-Fi card for it", "on", REFUSED, "cannot be an access point"),
    ("no Wi-Fi card for it", "start", REFUSED, "cannot be an access point"),
    ("not allowed", "on", REFUSED, "may not change the network"),
    ("not allowed", "start", REFUSED, "may not change the network"),
    ("not allowed", "remove", REFUSED, "may not change the network"),
]
