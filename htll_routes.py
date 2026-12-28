"""Channel policy shared by AURA and Receiver. Legacy channels inherit both global directions."""
import re

def identifier(value):
    return isinstance(value,str) and bool(re.fullmatch("[1-9][0-9]{0,19}",value)) and int(value)<2**64

def validate_routes(s):
    rules=s.get("channels",{})
    if type(rules)!=dict or not rules.keys()<=set(s["chat_channels"]):
        raise ValueError("channel scope")
    size=0
    for row in rules.values():
        if type(row)!=dict or not row.keys()<=set(("incoming","auto","native","slash","members","users")):
            raise ValueError("channel fields")
        for k,v in row.items():
            if k=="users":
                if type(v)!=dict or not all(identifier(i) and type(b)==bool for i,b in v.items()):
                    raise ValueError("channel grants")
                size+=len(v)
            elif type(v)!=bool:
                raise ValueError("channel switch")
    if size>96:raise ValueError("too many channel exceptions")
    return s

def allowed(s,cid,kind,user,owner):
    f=s["features"]
    if not f["chat_enabled"] or cid not in s["chat_channels"]:return False
    rule=s.get("channels",{}).get(cid,{})
    if kind=="incoming":return f["hytale_to_discord"] and rule.get(kind,True)
    if not identifier(user) or kind not in ("auto","native","slash"):return False
    if user!=owner and not rule.get("users",{}).get(user,rule.get("members",False)):return False
    return rule.get(kind,True) and f["discord_to_hytale"] if kind=="auto" else rule.get(kind,False)

