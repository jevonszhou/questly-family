# Questly Web 公测前更新日志 / Pre-beta release notes

这里保留从 1.7.6 到 1.23.4 的开发版本记录。首次公开测试从 1.0.0 Beta 开始，应用内仅显示公测及之后的更新。

This archive covers development builds 1.7.6 through 1.23.4. The in-app changelog starts with the first public beta, 1.0.0 Beta.

## 1.23.4 · 2026-12-17

**简体中文**

- 家长和孩子都可以在首页和积分账户查看积分趋势。选择近 7 天或近 30 天，即可查看每日获得的积分和本期收支。
- 在积分账户切换统计周期时，本期净变动同步更新。家长切换孩子时会保留所选周期。
- 家长模式的历史记录将四个分类移到筛选栏左侧，类型和日期筛选紧随其后，搜索框移到右侧。

**English**

- Parents and children can now see points trends on the home page and in the points account. Choose the last 7 or 30 days to see daily earnings and the total points earned and spent.
- The net change in the points account updates when you change the date range. Parents keep the selected range when switching children.
- In parent mode, the four history tabs now appear on the left, followed by the type and date filters. The search box is on the right.

## 1.23.3 · 2026-12-17

**简体中文**

- 登录、注册和找回密码页面为手机状态栏留出空间，应用标志和语言菜单不再与系统图标重叠。
- 选择身份、输入 PIN 和查看隐私政策时，页头从开始滚动就保持固定，并采用与家庭总览一致的半透明磨砂效果。
- 手机底栏取消了选中项的背景色，保留实心图标和主题色来标明当前页面。

**English**

- On phones, the logo and language menu now sit below the status bar on the sign-in, registration and password reset screens.
- Headers stay in place as soon as you start scrolling on the profile selection, PIN and privacy screens. They now use the same frosted glass effect as the family dashboard.
- The active tab in the mobile navigation bar now uses a solid icon and the theme color without a background highlight.

## 1.23.2 · 2026-12-17

**简体中文**

- 首页奖励改为横向轮播。手机上可左右滑动，电脑上可拖动或悬停后点击箭头切换。轻点奖励即可打开兑换窗口。
- 手机网页和鸿蒙应用统一了底栏图标和配色。选中项使用实心图标，其他项使用线框图标。
- 鸿蒙客户端 1.0.21 下拉刷新时，底部导航栏保持固定。可在「关于应用」查看系统版本和客户端版本。

**English**

- Rewards on the home page now slide horizontally. Swipe on a phone, or drag or hover and click the arrows on a computer. Tap a reward to open the redemption dialog.
- The bottom bar uses the same icons and colors on the mobile web and in the HarmonyOS app. The selected tab has a solid icon and other tabs have outlines.
- In HarmonyOS app 1.0.21, the bottom navigation bar stays in place when you pull to refresh. About shows both the system and app versions.

## 1.23.1 · 2026-12-16

**简体中文**

- 切回前台时，页面会结束中断的切换动画。网页加载提示改为居中显示。
- 鸿蒙客户端 1.0.20 支持在页面顶部下拉刷新，并在网页进程异常退出后尝试恢复。关于应用分别显示网页和客户端版本。
- 孩子的历史记录将分类和筛选放在左侧，搜索放在右侧。

**English**

- Returning to the app clears interrupted page transitions. Loading feedback now appears in the center of the screen.
- HarmonyOS 1.0.20 supports pull to refresh and tries to recover if the web renderer exits. About now shows web and app versions separately.
- In child history, record types and filters are on the left and search is on the right.

## 1.23.0 · 2026-12-16

**简体中文**

- 家长打开任务管理、审核申请和历史记录时，默认查看所有孩子，也可以单独筛选一个孩子。
- 家长和孩子都可以从右上角的模式菜单切换全站外观。语言菜单和奖励兑换窗口的样式也已统一。
- 宠物规则支持将兑换奖励与生命值联动。开启后，兑换会扣除生命值，退款时返还实际扣除的生命值。
- 家长可在「我的账号」集中管理用户名、PIN 和联系方式。通知保留在应用内，已移除外部通知渠道和家庭数据分析页。

**English**

- Parents now see all children by default in Quests, Approvals and History. Choose a child to filter the list.
- Parents and children can choose a site-wide theme from the mode menu. Language menus and reward dialogs now look the same in both modes.
- Pet rules can now link reward redemptions to HP. When enabled, redemptions cost HP and refunds restore the HP lost.
- Parents can manage their username, PIN and contact details in My Account. Notifications stay in the app. External notification channels and the family analytics page have been removed.

## 1.22.0 · 2026-12-16

**简体中文**

- 页头按家庭时区显示日期和时间。家庭邀请码支持一键复制，更新日志随语言设置切换。
- 宠物规则移到宠物状态页，家长和孩子可以用相同的方式查看生命值历史。Questly Pro 移到系统设置顶部。
- 创建任务时可按名称选择图标。在家庭总览中可以切换奖励，点击图片即可兑换。
- 日期范围和显示列改为下拉筛选。数据表默认隐藏编号、头像和图标，开发与自托管工具移至运营后台。

**English**

- The header shows the date and time in your family’s time zone. Copy invitation codes in one click and read release notes in your chosen language.
- Pet rules are now on the pet page. Parents and children see the same health history layout. Questly Pro is at the top of Settings.
- Choose a task icon by name. Browse rewards on the dashboard and select a reward to redeem it without leaving the page.
- Date and column filters open in place. Data tables hide IDs, avatars and icons by default. Self-hosting tools are now in the admin console.

## 1.21.0 · 2026-12-16

**简体中文**

- 任务管理按任务列出孩子的进度，全家通用任务单列。家长可代孩子提交申请，审核通过后发放积分。
- 支持家长代兑换，优化奖励图标和库存编辑，下架后禁用兑换。统一宠物档案、生命值历史与孩子筛选样式。
- 优化模式切换、通知与审核入口、历史记录、系统设置和更新日志。日期按家庭时区显示，设置中可选择时区。
- 优化页面局部更新、统计周期切换和分类提示，切换宠物时保留当前页面。支持按站点配置备案信息。

**English**

- Quest management shows each child’s progress by quest and lists shared quests once. Parents can submit for a child. Points are awarded after approval.
- Parents can redeem rewards for a child. Reward icons and stock are easier to edit, and hidden rewards cannot be redeemed. Pet profiles, health history and child filters have a consistent layout.
- Improved mode switching, notifications, review shortcuts, history, settings and release notes. Dates use the family time zone, which you can change in Settings.
- Improved partial page updates, date range switching and feedback messages. Switching pets keeps you on the current page. Site registration details can be configured for each deployment.

## 1.20.4 · 2026-12-15

**简体中文**

- 新建家庭和已有家庭默认使用新版家长端和孩子端界面。

**English**

- New and existing families now use the updated parent and child views by default.

## 1.20.3 · 2026-12-14

**简体中文**

- 修复家长模式、孩子模式和加减分等弹窗再次打开后无法点击关闭的问题。

**English**

- Fixed a problem that prevented the mode switcher and point adjustment dialogs from closing after they were reopened.

## 1.20.2 · 2026-12-14

**简体中文**

- 登录页新增找回密码入口，可使用已验证邮箱接收验证码并重置密码。
- 家庭身份选择、PIN 验证和创建、加入、恢复家庭页面统一使用新版登录风格。
- 适配鸿蒙 1.0.18 的华为账号登录按钮，调整桌面端内容宽度。

**English**

- Reset a forgotten password from the sign-in page using a code sent to your verified email address.
- Profile selection, PIN verification and the pages for creating, joining and restoring families now match the sign-in page.
- Updated the Huawei sign-in button for HarmonyOS app version 1.0.18 and adjusted the desktop layout width.

## 1.20.1 · 2026-12-14

**简体中文**

- 登录和注册页沿用家庭首页的绿色配色与宠物插画，统一手机和电脑端布局。
- 密码输入框支持显示和隐藏密码，改进邮箱验证码的发送提示及中英文文案。

**English**

- Sign-in and registration now use the dashboard’s green palette and pet illustrations on phones and computers.
- Show or hide passwords as you type. Updated email code messages and wording in Chinese and English.

## 1.20.0 · 2026-12-14

**简体中文**

- 完善家庭会员续费、订单取消及支付超时后的查单流程，购买按渠道配置开放。
- 运营后台可按订单号查询退款并核对异常交易，整单退款成功后同步家庭权益。

**English**

- Improved membership renewals, order cancellation and payment checks after a timeout. Purchases are available on enabled channels.
- Operators can look up refunds by order number and review unusual transactions. A full refund updates the family’s membership benefits.

## 1.19.0 · 2026-12-14

**简体中文**

- 完善短信登录验证、重新发送和更换号码流程，发送后仅展示手机号尾号。
- 改进微信身份冲突与授权取消处理，补充华为一键登录失败时的普通登录提示。渠道按配置开放。

**English**

- Improved SMS verification, resending codes and changing phone numbers. Only the last digits appear after a code is sent.
- Improved handling of WeChat account conflicts and canceled authorizations. If Huawei quick sign-in fails, instructions explain how to sign in normally. Availability depends on channel settings.

## 1.18.0 · 2026-12-14

**简体中文**

- 家庭 API 支持按家庭试点，运营后台可查看开放范围。
- 家庭 API 补充孩子和奖励清单，改进待审核列表翻页与导出列校验。

**English**

- The Family API can be enabled for selected families. Operators can check which rollout mode is active.
- The Family API now lists children and rewards, with improved pagination for pending requests and validation of export columns.

## 1.17.1 · 2026-12-14

**简体中文**

- 优化任务列表和页面切换速度，减少慢网下连续点击产生的重复请求。
- 断网后可重新核对提交结果。返回应用时自动刷新家庭页面，保留正在编辑的内容。

**English**

- Faster quest lists and page changes. Repeated taps on slow connections now trigger fewer duplicate requests.
- Check submission results after reconnecting. Family pages refresh when you return to the app and preserve edits in progress.

## 1.17.0 · 2026-12-14

**简体中文**

- 仅使用 PIN 的家长可通过专用邀请码关联自己的账号，保留原家庭身份和历史记录。
- 运营后台统一为新版布局，支持查询家庭邀请、设置有效期和查看服务渠道状态。
- 修正会员价格的上下架状态，区分待生效版本和已替代版本。

**English**

- Parents who use only a PIN can link an account with a special invitation code and keep their profile and history.
- The redesigned admin console lets operators find invitations, set expiration times and check service availability.
- Membership prices now distinguish scheduled versions from superseded ones and show their availability correctly.

## 1.16.5 · 2026-12-14

**简体中文**

- 家庭与孩子页面分开列出孩子和家长，支持停用和恢复孩子，保留积分、宠物和历史记录。
- 家庭邀请和解绑可在家庭与孩子页面直接办理，家长 PIN 移至我的账号中的账号信息。

**English**

- Children and parents appear in separate lists. Deactivating and reactivating a child preserves points, pets and history.
- Manage invitations and leave a family from the family page. Parent PIN settings moved to My Account.

## 1.16.4 · 2026-12-14

**简体中文**

- 手机网页和鸿蒙端的悬浮底栏统一为 56px 高，鸿蒙端底栏下移，调整了图标、文字和选中样式。

**English**

- The mobile web and HarmonyOS navigation bars are both 56 pixels tall. The HarmonyOS bar sits lower, with updated icons, labels and selection highlights.

## 1.16.3 · 2026-12-14

**简体中文**

- 手机网页和鸿蒙端的悬浮底栏增加向上渐隐的毛玻璃效果，末尾内容可完整滚出底栏。

**English**

- The floating bottom bar fades into the page on mobile web and HarmonyOS. The last items can scroll fully above it.

## 1.16.2 · 2026-12-14

**简体中文**

- 手机网页的新版家长和孩子页面与鸿蒙端共用毛玻璃顶栏，滚动时背景向下渐隐。

**English**

- The new parent and child views on mobile web share the frosted header used on HarmonyOS, with a subtle fade while scrolling.

## 1.16.1 · 2026-12-14

**简体中文**

- 鸿蒙手机新版家长和孩子页面的固定顶栏与状态栏共用毛玻璃背景，向下渐隐。

**English**

- On HarmonyOS phones, parent and child views share a frosted background across the fixed header and status bar.

## 1.16.0 · 2026-12-14

**简体中文**

- 最后一位家长归档家庭后，可在未绑定其他家庭时，使用账号密码和原家长 PIN 恢复家庭。
- 恢复后保留孩子和历史记录，其他家长需重新受邀，旧邀请码继续失效。
- 鸿蒙端会员页显示购买开放状态，已生效的家庭会员权益不受影响。

**English**

- The last parent to archive a family can restore it with an account password and the original PIN if they have not joined another family.
- Restoring a family keeps children and history. Other parents need new invitations, and old codes remain invalid.
- The HarmonyOS membership page shows whether purchases are available. Existing family benefits remain active.

## 1.15.0 · 2026-12-14

**简体中文**

- 家长总览和审核页分开展示任务待审核与奖励待交付，分别显示数量。
- 拒绝兑换前显示将退还的积分，处理后可在兑换记录中核对实际退款。
- 有家庭分析权限的家庭中，创建者与已绑定的家长本人均可导出全家数据和当前表。

**English**

- The dashboard and review page show separate counts for quests awaiting review and rewards awaiting delivery.
- See how many points will be returned before rejecting a redemption. Check the refund in the redemption history.
- In families with analytics access, the creator and linked parents can export all family data or just the current table.

## 1.14.0 · 2026-12-14

**简体中文**

- 新版积分账户显示累计获得和近 7 天、近 30 天的积分净变动。
- 新建孩子的初始积分单列为期初积分，不计入累计获得。历史流水保持原分类。
- 手动加扣分按家庭限额校验，输入时同步显示单次上限和预计余额。

**English**

- The points account shows lifetime earnings and the net change over the past 7 or 30 days.
- Starting points for new children appear as an opening balance and do not count toward lifetime earnings. Existing records keep their categories.
- Manual adjustments respect family limits and show the maximum adjustment and projected balance as you type.

## 1.13.0 · 2026-12-14

**简体中文**

- 数据视图可自选列，CSV 导出沿用当前列，并记录家庭数据导出的审计信息。
- 加扣分和奖励兑换显示预计余额，宠物插画按当前物种显示。
- 新增自托管部署包和开发文档。积分趋势遵循家庭分析权限。

**English**

- Choose which columns to show and export to CSV. Family data exports are logged for auditing.
- Point adjustments and reward redemptions show the projected balance. Pet illustrations match the current species.
- Added a self-hosting package and developer documentation. Access to point trends follows family analytics permissions.

## 1.12.8 · 2026-12-14

**简体中文**

- 孩子可在任务申请中填写说明，系统保留提交时的任务步骤。
- 家长可填写审核意见，孩子可在通知和申请记录中查看，并在驳回后重新提交。

**English**

- Children can add notes to quest submissions. A copy of the quest steps is kept when they submit.
- Parents can add review comments. Children can read them in notifications and request history, then resubmit rejected requests.

## 1.12.7 · 2026-12-14

**简体中文**

- 手机网页和鸿蒙应用的固定顶栏采用透明背景，滚动内容可从顶栏后方经过。

**English**

- On mobile web and HarmonyOS, content scrolls beneath a transparent, fixed header.

## 1.12.6 · 2026-12-14

**简体中文**

- 手机网页和鸿蒙应用滚动时固定标题、通知和身份切换顶栏。
- 鸿蒙应用的内容可从半透明状态栏后方滚过，并隐藏页面滚动条。

**English**

- The title, notifications and profile switcher stay in view while scrolling on mobile web and HarmonyOS.
- On HarmonyOS, content scrolls behind the translucent status bar and the page scrollbar is hidden.

## 1.12.5 · 2026-12-14

**简体中文**

- 手机网页与鸿蒙应用共用悬浮磨砂底栏，家长和孩子模式均支持。
- 底栏按系统手势区悬浮，页面滚到底时仍能完整查看内容。

**English**

- Parents and children now share a floating frosted navigation bar on mobile web and HarmonyOS.
- The bar floats above the system gesture area, leaving the end of the page accessible.

## 1.12.4 · 2026-12-14

**简体中文**

- 修复手机网页和鸿蒙应用中底部导航遮挡最后一张内容卡片的问题。

**English**

- Fixed the bottom navigation covering the last card on mobile web and HarmonyOS.

## 1.12.3 · 2026-12-14

**简体中文**

- 孩子模式新增独立的我的任务页面，可查看周期和状态，在页内勾选步骤并提交申请。
- 历史记录新增奖励订单与宠物事件，支持按家庭时区筛选日期并联查积分流水。

**English**

- Children now have a My Quests page to check schedules and status, complete steps and submit requests.
- History now includes reward orders and pet events. Filter dates in the family time zone and open related point transactions.

## 1.12.2 · 2026-12-13

**简体中文**

- 家长端的家庭成员和系统设置支持局部切换，保留原有导航。
- 局部切换后可继续使用成员编辑、家庭设置、更新日志和关于应用弹窗。

**English**

- Parents can switch between family members and system settings without reloading navigation.
- Member editing, family settings, release notes and app information dialogs remain available after a partial page change.

## 1.12.1 · 2026-12-13

**简体中文**

- 历史记录中的积分流水切换筛选条件后即时更新。
- 数据视图支持切换五类结构化数据，以及下载当前表 CSV 和家庭数据 JSON。

**English**

- Point history updates immediately when you change filters.
- Data View offers five tables. Download the current table as CSV or all family data as JSON.

## 1.12.0 · 2026-12-13

**简体中文**

- 奖励兑换以确认时的价格成交，退款按原扣款和库存凭证处理。
- 积分流水可按类型筛选、按原因搜索和分页。
- 会员分析按家庭时区分别统计任务奖励、手动加扣、兑换与退款。

**English**

- Rewards use the price at confirmation. Refunds follow the original charge and stock records.
- Filter point transactions by type, search by reason and move between pages.
- Membership analytics use the family time zone and separate quest earnings, manual adjustments, redemptions and refunds.

## 1.11.0 · 2026-12-13

**简体中文**

- 家庭新版布局开始试点。
- 任务名额在提交事务内校验，重复积分请求只记一次。
- 儿童首页可刷新审核结果，查看流水编号和宠物生命值变化。

**English**

- Started rolling out the new family layout to selected families.
- Quest limits are checked during submission. Duplicate point requests are recorded only once.
- Children can refresh review results and see transaction IDs and pet health changes on their home page.

## 1.10.0 · 2026-12-12

**简体中文**

- 切换菜单时正文立即淡出，加载提示显示在屏幕中央，新页面就绪后淡入。
- 儿童首页、商城、收藏和宠物页支持局部切换。
- 家长审批、儿童任务提交和奖励兑换支持局部提交与状态刷新。

**English**

- When you switch pages, content fades out and a centered loading indicator appears until the next page fades in.
- Children can switch between Home, Shop, Collections and Pets without a full page reload.
- Parent reviews, child quest submissions and reward redemptions update in place.

## 1.9.0 · 2026-12-10

**简体中文**

- 家长首页、任务与奖励商城支持局部切换，保留顶部导航。
- 页面切换增加内容淡入淡出、浏览历史和滚动位置恢复。
- 网页和鸿蒙端均可使用家长导航试点。

**English**

- Parents can switch between Home, Quests and Rewards while keeping the header in place.
- Added transitions, browser history and scroll position restoration.
- The new parent navigation is available for testing on the web and HarmonyOS.

## 1.8.0 · 2026-12-10

**简体中文**

- 运营后台采用新的侧栏导航和仪表盘布局。
- 运营概览显示注册用户、家庭、有效会员家庭和近 7 天活跃用户。
- 家庭清单、会员管理和近期操作记录采用表格展示。

**English**

- The admin console now has a sidebar and a redesigned dashboard.
- The dashboard shows registered users, families, active family memberships and users active in the last 7 days.
- Family lists, memberships and recent activity now appear in tables.

## 1.7.9 · 2026-12-09

**简体中文**

- 更新日志显示各版本的发布日期。
- 设置首页的 Questly Pro 入口可直接打开家庭会员页面。
- 用户名、联系方式和登录方式统一放在账号信息中。

**English**

- The changelog shows when each version was released.
- Open the family membership page from Questly Pro in Settings.
- Manage your username, contact details, and sign-in methods under Account details.

## 1.7.8 · 2026-12-09

**简体中文**

- 设置页的关于区域改为独立入口，集中查看应用版本和联系方式。
- 更新日志支持按版本查看，隐私政策可从设置页直接打开。

**English**

- Open About from Settings to view the app version and support contacts.
- Browse the changelog by version and open the privacy policy directly from Settings.

## 1.7.7 · 2026-12-09

**简体中文**

- 设置页新增应用信息、更新日志和隐私政策入口。
- 账号页集中管理用户名、联系方式和第三方登录方式。
- 家庭页通过一次性邀请码添加家长，会员管理移至设置页。

**English**

- Settings now includes app information, a changelog, and the privacy policy.
- Manage your username, contact details, and linked sign-ins on the account page.
- Invite parents with one-time codes on the family page and manage membership in Settings.

## 1.7.6 · 2026-12-09

**简体中文**

- 网页支持注册新账号并通过邮件验证码激活。
- 首次使用华为账号登录时，保存完整资料后才创建 Questly 账号。

**English**

- Register on the web and activate your account with a code sent by email.
- Your first Huawei sign-in creates a Questly account after you save your profile.
