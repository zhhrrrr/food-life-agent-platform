import unittest, re, tempfile
from pathlib import Path
import route_candidate as r

class Routes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text=r.render()
        cls.files={"/index.html","/assets/index-deadbeef.js","/images/meal-1.jpg","/favicon.svg","/icons.svg"}
    def route(self,path,method="GET"):
        return r.resolve_canonical(self.text,path,method,self.files)
    def test_aliases_method_query(self):
        cases=[
          ("/user-api/login","POST","/api/user/login"),
          ("/user-api/me","GET","/api/user/me"),
          ("/business-api/shop/of/category?categoryId=5&sort=desc","GET","/api/shop/of/category?categoryId=5&sort=desc"),
          ("/trade-api/orders/8/refund/apply","POST","/api/trade/orders/8/refund/apply"),
          ("/trade-api/pay/callback/alipay?sign=a%2Bb","POST","/api/trade/pay/callback/alipay?sign=a%2Bb"),
          ("/api/shop-category/list","GET","/api/shop-category/list"),
          ("/api/agent/runs?x=%20","POST","/api/agent/runs?x=%20"),
          ("/health","GET","/health"),
        ]
        for path,m,dest in cases:
            with self.subTest(path=path):
                got=self.route(path,m)
                self.assertEqual((got["kind"],got["method"],got["target"],got["auth"]),("gateway",m,dest,True))
    def test_sse_path(self):
        got=self.route("/api/agent/runs/demo/events?request_id=synthetic%2F1")
        self.assertEqual(got["target"],"/api/agent/runs/demo/events?request_id=synthetic%2F1")
        self.assertTrue(got["stream_unbuffered"])
        self.assertFalse(self.route("/api/shop-category/list")["stream_unbuffered"])
    def test_known_spa_paths(self):
        for p in ["/","/login","/login/","/orders","/orders/?return=1","/shops/123","/shops/123/",
                  "/operations/audit","/operations/orders","/operations/stock","/operations/refunds","/operations/messages"]:
            with self.subTest(p=p):
                self.assertEqual(self.route(p),{"kind":"file","path":"/index.html"})
    def test_static_paths(self):
        for p in self.files:
            self.assertEqual(self.route(p),{"kind":"file","path":p})
    def test_unknown_paths_not_spa(self):
        for p in ["/assets/unknown.js","/images/missing.jpg","/shops/xx","/operations/dev","/does-not-exist",
                  "/apiish/x","/health-extra","/user-apiish/x","/swagger-ui.html","/v3/api-docs",
                  "/api","/api/agent","/trade-api","/business-api","/user-api"]:
            with self.subTest(p=p):
                self.assertEqual(self.route(p),{"kind":"status","status":404})
    def test_internal_not_proxied(self):
        for p in ["/internal","/internal/release-identity","/actuator","/actuator/health","/api/internal",
                  "/api/internal/state","/business-api/internal/state"]:
            self.assertEqual(self.route(p),{"kind":"status","status":404})
    def test_post_spa_refused(self):
        for p in ["/","/orders","/shops/1","/index.html"]:
            self.assertEqual(self.route(p,"POST"),{"kind":"status","status":405})
    def test_missing_index_refused(self):
        self.assertEqual(r.resolve_canonical(self.text,"/orders",files=set()),{"kind":"status","status":404})
    def test_protected_gateway_endpoint_not_turned_into_spa(self):
        self.assertEqual(self.route("/business-api/business/operations/cache/preheat","POST")["kind"],"gateway")
        self.assertIn("proxy_intercept_errors off;",self.text)
    def test_spoof_header_stripping_all_locations(self):
        for m,p,ds in r.parse_locations(self.text):
            if any(c.startswith("proxy_pass ") for c in ds):
                for name in ("X-User-Id","X-User-Nickname","X-User-Icon","X-Internal-Call","X-Internal-Secret"):
                    self.assertIn(f'proxy_set_header {name} "";',ds)
                self.assertIn("proxy_set_header X-Forwarded-For $remote_addr;",ds)
                self.assertIn("proxy_set_header Authorization $http_authorization;",ds)
                self.assertIn("proxy_pass_request_body on;",ds)
                self.assertNotIn("proxy_method", " ".join(ds))
    def test_no_listener_tls_or_upstream_endpoints(self):
        self.assertNotRegex(self.text,r"(?m)^\s*(listen|ssl_certificate|root|upstream|server)\s")
        self.assertEqual(set(re.findall(r"proxy_pass http://([^/;]+)",self.text)),{"food_gateway"})
    def test_noncanonical_not_modeled(self):
        for p in ["//external.example/api","/api/../internal","/api/%2e%2e/internal","/api//users","/api/\\internal","/api?x=1#frag"]:
            with self.assertRaises(ValueError):
                self.route(p)
    def test_duplicate_location_refused(self):
        with self.assertRaises(ValueError):
            r.parse_locations(self.text+"location / {\nreturn 200;\n}\n")
    def test_wrong_preview_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            f=Path(tmp)/"foo.zip"; f.write_bytes(b"not the sealed zip")
            with self.assertRaises(ValueError):
                r.preview_files(f)
    def test_deterministic_render(self):
        self.assertEqual(self.text,r.render())
    def test_source_drift_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in r.SOURCE:
                f=Path(tmp)/name; f.parent.mkdir(parents=True,exist_ok=True); f.write_text("changed",encoding="utf-8")
            with self.assertRaisesRegex(ValueError,"fingerprint changed"):
                r.audit(tmp,"not_needed.zip")
if __name__=="__main__":
    unittest.main()
