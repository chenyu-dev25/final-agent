"""Exercise the actual relationship map with an offline, synthetic graph."""
from pathlib import Path
import unittest

from playwright.sync_api import sync_playwright

ASSETS = Path(__file__).resolve().parents[1] / "prototype/openwork-preview/assets"


class PortraitLayoutTests(unittest.TestCase):
    def test_network_geometry_and_sources(self):
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(reduced_motion="reduce")
            page.set_content('<div id="map" style="width:748px;height:660px"></div>')
            page.add_style_tag(path=ASSETS / "portrait-graph.css")
            page.add_script_tag(path=ASSETS / "portrait-graph.js")
            page.evaluate("""() => {
              const nodes = [{id:'me', label:'测试用户'}], edges = [];
              const add = (source, relation, label) => {
                const target = String(nodes.length);
                nodes.push({id:target, label});
                edges.push({source, target, relation, sources:[nodes.length]});
              };
              for (const name of ['Photo Lab','自然风光','摄影工作坊','先看效果','作品计划','多设备协作'])
                add('me', '喜欢', name);
              Object.assign(edges[4], {basis:'observed', relation:'参与'});
              for (let i=0; i<31; i++) add(String(i%6+1),'相关','作品'+i);
              edges.push({source:'2', target:'7', relation:'参与', sources:[99]});
              window.mapUI = FAPortrait.mount(document.querySelector('#map'), {
                onSource: id => window.selectedSource = id
              });
              mapUI.update({nodes, edges});
            }""")
            for width, height in [(748, 660), (540, 390), (539, 580), (368, 597), (1300, 780)]:
                with self.subTest(width=width, height=height):
                    issues = page.evaluate("""([w,h]) => {
                      const map = document.querySelector('#map');
                      Object.assign(map.style, {width:w+'px',height:h+'px'});
                      mapUI.resize();
                      const bounds = map.getBoundingClientRect();
                      const labels = [...map.querySelectorAll(
                        '.fap-label,.fap-tag,.fap-icon,.fap-hub,.fap-expand,.fap-sat,.fap-hint')];
                      const boxes = labels.map(e=>e.getBoundingClientRect());
                      const problems = [];
                      for (const [i,a] of boxes.entries()) {
                        if (a.left<bounds.left || a.right>bounds.right || a.top<bounds.top || a.bottom>bounds.bottom)
                          problems.push(labels[i].className+' clipped');
                        for (let j=0;j<i;j++) {
                          const b = boxes[j];
                          if (Math.min(a.right,b.right)>Math.max(a.left,b.left) &&
                              Math.min(a.bottom,b.bottom)>Math.max(a.top,b.top))
                            problems.push(labels[i].className+' overlaps '+labels[j].className);
                        }
                      }
                      return problems;
                    }""", [width, height])
                    self.assertEqual(issues, [])
                    if width >= 540:
                        self.assertEqual(page.locator(".fap-sat").count(), 31)
                        self.assertEqual(page.locator(".fap-branch").count(), 32)
                        self.assertTrue(page.locator(".fap-hit").evaluate_all("""paths=>paths.every(
                          p=>p.getAttribute('d') === p.previousElementSibling.getAttribute('d'))"""))
            page.locator(".fap-tag").nth(4).click()
            self.assertEqual(page.evaluate("window.selectedSource"), 6)
            page.locator(".fap-expand").first.click()
            self.assertEqual(page.locator(".fap-hub").inner_text(), "Photo Lab")
            page.locator(".fap-tool").first.click()
            self.assertEqual(page.locator(".fap-sat").count(), 31)
            browser.close()
