"""Single source of the Web version and public release notes."""

from datetime import date

__version__ = "1.0.0-beta"
VERSION_LABEL = __version__.replace("-beta", " Beta")

# Earlier development builds are archived in docs/archive/web-release-notes-before-beta.md.
RELEASE_NOTES = (
    (VERSION_LABEL, date(2026, 12, 17), (
        "欢迎体验 Questly 首个公测版！邀请家人加入同一个家庭，在家长模式和孩子模式之间切换。",
        "把阅读、运动或家务设为每日或每周任务。孩子完成后提交，家长审核通过即可发放积分。",
        "在首页和积分账户查看近 7 天或 30 天的积分趋势，也可以按日期和类型查找历史记录。",
        "和孩子一起约定奖励和所需积分。孩子可以用积分兑换一次家庭电影夜或周末出游。",
        "领养虚拟宠物，给它起名字。家长可以设置哪些积分变动会影响宠物的生命值。",
        "在网页和鸿蒙应用中使用同一份家庭数据，自选外观主题，随时切换简体中文和英语。",
    )),
)
