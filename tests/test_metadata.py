"""播放页标题的来源、歧义与文件名边界。"""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vdl_core.metadata import playback_page_title, video_title


class PageTitleTests(unittest.TestCase):
    def test_nested_body_title_over_site_or_generic_metadata(self):
        html = ('<meta property="og:site_name" content="示例站">'
                '<meta property="og:title" content="示例站"><title>在线播放</title>'
                '<h1>微积分 <span>第 3 课</span> &amp; 应用</h1>')
        self.assertEqual(playback_page_title(html), "微积分 第 3 课 & 应用")

    def test_explicit_article_heading_keeps_episode_and_punctuation(self):
        html = ('<title>播放页</title><h1>课程中心</h1><article>'
                '<h2 class="large entry-title">采样与量化 - 第 2 集</h2></article>')
        self.assertEqual(playback_page_title(html), "采样与量化 - 第 2 集")
        nested = '<div class="video-title"><div>采样</div>与量化<br>第 2 集</div>'
        self.assertEqual(playback_page_title(nested), "采样与量化 第 2 集")

    def test_json_ld_requires_a_video_not_just_a_name(self):
        html = ('<title>在线播放</title><script type="application/ld+json">{bad</script>'
                '<script type="application/ld+json">{"@graph":['
                '{"@type":"Organization","name":"站点"},'
                '{"@type":"VideoObject","name":"向量的长度"}]}</script>')
        self.assertEqual(playback_page_title(html), "向量的长度")

    def test_video_in_main_entity_and_ambiguous_video_names(self):
        html = ('<script type="application/ld+json">[{"mainEntity":'
                '{"@type":["Thing","VideoObject"],"headline":"第一讲"}}]</script>')
        self.assertEqual(playback_page_title(html), "第一讲")
        self.assertIsNone(playback_page_title(html + html.replace("第一讲", "第二讲")))

    def test_only_strip_known_site_and_generic_phrases(self):
        site = '<meta property="og:site_name" content="示例站">'
        self.assertEqual(playback_page_title(site + '<title>一日游 - 示例站</title>'), "一日游")
        self.assertIsNone(playback_page_title(site + '<title>在线播放 | 示例站</title>'))
        self.assertEqual(playback_page_title('<title>在线播放技术 - 原理</title>'), "在线播放技术 - 原理")

    def test_ignore_sidebar_and_svg_titles_and_keep_social_fallback(self):
        html = ('<aside><h1>你可能喜欢</h1></aside><svg><title>播放</title></svg>'
                '<meta property="og:title" content="在线观看">'
                '<meta name="twitter:title" content="木工基础"><title>课程中心</title>')
        self.assertEqual(playback_page_title(html), "木工基础")

    def test_video_details_heading_with_icon_and_ui_headings(self):
        html = ('<title> 示例站 </title><h1><a class="logo">Free video</a></h1>'
                '<div id="videodetails" class="videodetails-card">'
                '<h4 class="login_register_header"><img src="images/icon.png">'
                ' 身体协调训练第 2 课？ </h4></div>'
                '<div id="videodetails"><h4 class="login_register_header">视频信息<br></h4></div>'
                '<div id="videodetails"><h4 class="login_register_header">此视频留言<br></h4></div>'
                '<div id="videodetails"><h2>Link</h2><h2>Embed</h2><h2>Social</h2></div>'
                '<span class="video-title">相关推荐标题</span>')
        self.assertEqual(playback_page_title(html), "身体协调训练第 2 课？")

    def test_details_heuristic_does_not_override_main_heading_with_related_or_comments(self):
        related = ('<h1>主标题</h1><div class="related-video-details">'
                   '<h4>推荐视频</h4></div>')
        self.assertEqual(playback_page_title(related), "主标题")
        comments = ('<h1>正文标题</h1><div id="videodetails">'
                    '<h4 class="login_register_header">Comments</h4></div>')
        self.assertEqual(playback_page_title(comments), "正文标题")

    def test_ui_title_filter_only_applies_to_details_source(self):
        self.assertEqual(video_title("Link"), "Link")
        self.assertEqual(video_title("Social"), "Social")
        json_ld = ('<script type="application/ld+json">'
                   '{"@type":"VideoObject","name":"Social"}</script>')
        self.assertEqual(playback_page_title(json_ld), "Social")
        self.assertEqual(playback_page_title('<title>Link</title>'), "Link")

    def test_filename_boundaries(self):
        self.assertEqual(playback_page_title('<h1>../课:1/2?</h1>'), "_课_1_2_")
        self.assertEqual(playback_page_title('<h1>CON.mp4</h1>'), "_CON")
        self.assertLessEqual(len(playback_page_title('<h1>' + '课' * 100 + '</h1>').encode()), 200)
        self.assertIsNone(playback_page_title('<h1>视频播放</h1><title>player</title>'))


if __name__ == "__main__":
    unittest.main()
