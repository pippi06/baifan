"""白饭当地日期的离线农历标签，只供面板展示，不生成节日任务。"""

from datetime import date


# 2000—2049 农历年的月长。以中国标准时间朔日为月首（按 Meeus 朔时公式
# 离线推算），低四位是闰月号，位 16 至 4 按月序标示大月，含闰月。
_YEAR_CODES = (
    0x192c0, 0x1a954, 0x1a940, 0x1b4a0, 0x0b552, 0x0ad40, 0x155b7, 0x04ba0, 0x125a0, 0x192b5,
    0x152a0, 0x16940, 0x16aa4, 0x15aa0, 0x0ab59, 0x09740, 0x14b60, 0x0a576, 0x0a560, 0x15260,
    0x0e954, 0x0d540, 0x15aa0, 0x09b52, 0x096c0, 0x14ae6, 0x149c0, 0x1a4c0, 0x1d265, 0x1aa60,
    0x0b540, 0x0d6a3, 0x12da0, 0x095db, 0x095a0, 0x149a0, 0x1a4b6, 0x1a4a0, 0x1aa40, 0x1b545,
    0x16b40, 0x0ada0, 0x095b2, 0x09360, 0x14977, 0x14960, 0x154a0, 0x16a55, 0x0da40, 0x15b40,
)
_SOLAR = {(1, 1): "元旦", (2, 14): "情人节", (3, 8): "妇女节", (5, 1): "劳动节",
          (5, 4): "青年节", (6, 1): "儿童节", (9, 10): "教师节", (10, 1): "国庆节"}
_LUNAR = {(1, 1): "春节", (1, 15): "元宵节", (2, 2): "龙抬头", (5, 5): "端午节",
          (7, 7): "七夕", (8, 15): "中秋节", (9, 9): "重阳节", (12, 8): "腊八节"}
_MONTHS = "正 二 三 四 五 六 七 八 九 十 冬 腊".split()
_DAYS = ("初一 初二 初三 初四 初五 初六 初七 初八 初九 初十 "
         "十一 十二 十三 十四 十五 十六 十七 十八 十九 二十 "
         "廿一 廿二 廿三 廿四 廿五 廿六 廿七 廿八 廿九 三十").split()


def labels(day: date) -> tuple[str, list[str]]:
    """超出年份范围只保留公历节日，闰月不重复节日。"""
    solar = _SOLAR.get((day.month, day.day))
    festivals = [solar] if solar else []
    offset = (day - date(2000, 2, 5)).days
    if offset >= 0:
        for code in _YEAR_CODES:
            leap = code & 15
            months = 13 if leap else 12
            length = months * 29 + (code >> 4).bit_count()
            if offset >= length:
                offset -= length
                continue
            for i in range(months):
                days = 29 + ((code >> (16 - i)) & 1)
                if offset >= days:
                    offset -= days
                    continue
                month = i + 1 - int(bool(leap and i >= leap))
                prefix = "闰" if leap and i == leap else ""
                festival = _LUNAR.get((month, offset + 1))
                if festival and not prefix:
                    festivals.append(festival)
                if i == months - 1 and offset == days - 1:
                    festivals.append("除夕")
                return f"{prefix}{_MONTHS[month - 1]}月{_DAYS[offset]}", festivals
    return "", festivals
