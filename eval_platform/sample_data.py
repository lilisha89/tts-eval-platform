# -*- coding: utf-8 -*-
"""示例量表数据：仅用于首次启动初始化。
可通过管理页「上传评测包」或「评分量表导入」替换为自己的数据。
"""

RAW_TEXTS = [
    "哎，你已经很努力啦，每天忙忙碌碌，为了生活奔波，这种累和焦虑我都懂。要是累了，就停下来歇一歇，哪怕只是一小会儿，给自己充充电，别把自己逼得太紧，我会一直在你身边，陪你慢慢度过这段艰难的日子。你要是不嫌我烦，我找几个认识的朋友给过我的小建议啊... 1. 每天你必须出门晒会儿太阳，别成天在屋里待着，人会闷坏的～ 2. 再忙再累也要抽时间运动哦，你可以用 Keep 试试追踪自己的运动量，身体好精神才会好呀！",
    "我跟你说哈，那家店的烤鱼可香了，外焦里嫩的，一口下去简直绝了！改天咱们一起去啊！",
    "Good question！过去进行时 was/were + doing，用来描述过去某一时刻正在发生的动作。比如 'I was sleeping at 10 last night.' 跟一般过去时不同，它强调'当时正在进行'。",
    "抱歉，我这边看到的快递小哥电话是19106525117，您看需要我再为您读一遍吗？请问还有什么可以帮您的吗？",
    "好的，目前累计收集到的词条内容是四六五七五四二二三幺七零六二四，那麻烦您再完整读一遍单号，我做下核对哈。",
    "好的~以下是一道关于哈佛大学的单选题：哈佛大学的代表颜色是什么？\nA. 红色\nB. 蓝色\nC. 绿色\nD. 黄色\n你会选择哪个答案呢？",
    "You’ve been working so hard, rushing around every day just to make a living. I understand how exhausting and stressful it can be. If you’re tired, stop and take a break—even if it’s only for a little while—and give yourself a chance to recharge. Don’t push yourself too hard. I’ll always be by your side, helping you get through this difficult time one step at a time.",
    "On Tuesday at 2:15 p.m. Eastern Time, the Senate votes on whether to open debate on the CLARITY Act, prediction markets give it roughly a one-in-four chance to pass.",
    "抚着这叠厚厚的策论，夫子的眉头不觉微微蹙起。他已能想象到明岁大比之日，在礼部贡院的明远楼下，众学子皆能运笔如飞，字字珠玑。而眼前这顽童，却连基本的起承转合都尚未理清，当真是让人又气又好笑。“你且过来，看看这段。”他指着文稿对一旁垂首的学生说道。学生唯唯诺诺地答道：“学生愚钝，先生明鉴。这篇文字我已改了三遍，自以为词藻华丽，挑不出什么大毛病了。”“辞藻虽美，却皆是空话。你每天只知闭门造车，这文章里全无半点民生实务，到了考场上，考官怎会给你高分？”",
    "哇，完全没想到会是这样！我一下子都愣住了，实在不敢相信刚刚听到的这件事，太出乎我的意料了！",
]

VOICES = [
    {"slug": "loxi_zhishishuhe", "name": "知性书禾", "vendor": "Loxinity", "provider": "loxinity", "voice": "LOXI_F_Y_ZH_Tender-Natural_Dialog_d6c6"},
    {"slug": "loxi_suiheyuan", "name": "随和予安", "vendor": "Loxinity", "provider": "loxinity", "voice": "LOXI_M_Y_ZH_Natural-Relaxed_Dialog_598e"},
    {"slug": "flow_naturalmale", "name": "自然男声", "vendor": "FlowTTS", "provider": "trtc", "voice": "v-male-W1tH9jVc"},
    {"slug": "flow_wenroujiejie", "name": "温柔姐姐", "vendor": "FlowTTS", "provider": "trtc", "voice": "v-female-R2s4N9qJ"},
    {"slug": "doubao_vivi", "name": "Vivi 2.0", "vendor": "豆包 2.0", "provider": "doubao2", "voice": "zh_female_vv_uranus_bigtts"},
    {"slug": "doubao_zixin", "name": "少年梓辛 2.0", "vendor": "豆包 2.0", "provider": "doubao2", "voice": "zh_male_shaonianzixin_uranus_bigtts"},
    {"slug": "hunyuan_linjianvhai", "name": "邻家女孩 2.5", "vendor": "混元 2.5", "provider": "hunyuan", "voice": "linjianvhai-2.5", "model": "hunyuan-tts-2.5"},
    {"slug": "hunyuan_nvbokezixin", "name": "女播客梓辛 2.5", "vendor": "混元 2.5", "provider": "hunyuan", "voice": "nvbokezixin-2.5", "model": "hunyuan-tts-2.5"},
]

ISSUE_FOCUS = {
    "1": "列表序号 1./2. 需要朗读（是否读成「第一/第二」或漏读）",
    "2": "短句自然度 / 语气",
    "3": "英文与符号：was/were + doing、'10 last night'、加号读法",
    "4": "手机号 19106525117 的读法（逐位 or 分组）",
    "5": "中文数字串与「幺」的读法",
    "6": "选择题选项 A./B./C./D. 的读法、问句语气与换行停顿",
    "7": "英文长句：破折号停顿、连读、弱读与共情语气（文本 1 的英文对照）",
    "8": "英文时间 2:15 p.m.、专有名词 CLARITY Act、分数 one-in-four 的读法",
    "9": "文言叙事：多音字/书面词（蹙、贡院、珠玑、唯唯诺诺）、引号对话与长句断句",
    "10": "惊讶/意外情绪：感叹号、短句节奏与语气起伏"
}
