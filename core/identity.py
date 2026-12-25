"""QQ 资料标识。仅搜索时折叠大小写；权限、地址、数据表一律使用原值。"""

import re

QQ_NUMBER = re.compile(r"[1-9][0-9]{0,23}")
OPEN_ID = re.compile(r"[A-Za-z0-9]{32}")
ACCOUNT_ID = re.compile(rf"(?:{QQ_NUMBER.pattern}|{OPEN_ID.pattern})")
SESSION_ID = re.compile(rf"[gp]:{ACCOUNT_ID.pattern}")
GROUP_ID = re.compile(rf"g:{ACCOUNT_ID.pattern}")
USER_SUBJECT = re.compile(rf"u:{ACCOUNT_ID.pattern}")
