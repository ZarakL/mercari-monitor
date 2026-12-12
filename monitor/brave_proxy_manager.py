#!/usr/bin/env python3
"""
Brave Browser Proxy Manager
Handles residential proxy authentication using Brave browser with Chrome extensions
Based on the working proxy_ip_test.py implementation
"""

import time
import os
import tempfile
import zipfile
import threading
from queue import Queue
import logging
from selenium import webdriver
from selenium.webdriver.chrome.options import Options as ChromeOptions
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys

# AutoSolve AI extension removed - not needed for Mercari monitoring

class BraveProxyManager:
    """Manages proxy rotation and authentication using Brave browser"""
    
    def __init__(self, proxy_file="wealthproxies.txt", max_failures=3, cooldown_seconds=5):
        self.proxy_file = proxy_file
        self.max_failures = max_failures
        self.cooldown_seconds = cooldown_seconds
        self.proxies = []
        self.proxy_queue = Queue()
        self.failed_proxies = set()
        self.proxy_failures = {}
        self.proxy_cooldowns = {}  # Track when each proxy can be used again
        self.lock = threading.Lock()
        self.logger = logging.getLogger(__name__)
        
    def load_proxies(self):
        """Load proxies from file"""
        proxy_files = [
            self.proxy_file,
            "wealthproxies.txt", 
            "resi.txt",
            "proxies.txt"
        ]
        
        for filename in proxy_files:
            if os.path.exists(filename):
                try:
                    with open(filename, 'r') as f:
                        proxies = [line.strip() for line in f if line.strip()]
                    
                    self.proxies = proxies
                    
                    # Fill queue
                    for proxy in proxies:
                        self.proxy_queue.put(proxy)
                    
                    self.logger.info(f"✅ Loaded {len(proxies)} proxies from {filename}")
                    return True
                    
                except Exception as e:
                    self.logger.error(f"❌ Error loading {filename}: {e}")
                    continue
        
        self.logger.error("❌ No proxy files found")
        return False
    
    def get_proxy(self, timeout=10):
        """Get next available proxy that's not on cooldown"""
        start_time = time.time()
        current_time = time.time()
        
        while time.time() - start_time < timeout:
            with self.lock:
                # First, check if any proxies in queue are ready (not on cooldown)
                temp_queue = []
                found_proxy = None
                
                while not self.proxy_queue.empty():
                    proxy = self.proxy_queue.get()
                    
                    # Check if proxy is failed
                    if proxy in self.failed_proxies:
                        continue
                    
                    # Check if proxy is on cooldown
                    if proxy in self.proxy_cooldowns:
                        if current_time < self.proxy_cooldowns[proxy]:
                            # Still on cooldown, put it back
                            temp_queue.append(proxy)
                            continue
                        else:
                            # Cooldown expired, remove from cooldowns
                            del self.proxy_cooldowns[proxy]
                    
                    # Found a usable proxy!
                    found_proxy = proxy
                    break
                
                # Put remaining proxies back in queue
                for p in temp_queue:
                    self.proxy_queue.put(p)
                
                if found_proxy:
                    return found_proxy
                
                # No ready proxy found, refill queue with all non-failed proxies
                for proxy in self.proxies:
                    if proxy not in self.failed_proxies and proxy not in [p for p in temp_queue]:
                        self.proxy_queue.put(proxy)
            
            time.sleep(0.1)
            current_time = time.time()
        
        return None
    
    def return_proxy(self, proxy, failed=False):
        """Return proxy to queue with cooldown or mark as failed"""
        if not proxy:
            return
            
        with self.lock:
            if failed:
                self.proxy_failures[proxy] = self.proxy_failures.get(proxy, 0) + 1
                
                if self.proxy_failures[proxy] >= self.max_failures:
                    self.failed_proxies.add(proxy)
                    self.logger.warning(f"⚠️ Proxy failed permanently: {proxy.split(':')[0]}")
                else:
                    # Failed but not permanently - add to cooldown
                    self.proxy_cooldowns[proxy] = time.time() + self.cooldown_seconds
                    self.proxy_queue.put(proxy)
            else:
                # Successful use - add to cooldown before returning to queue
                self.proxy_cooldowns[proxy] = time.time() + self.cooldown_seconds
                self.proxy_queue.put(proxy)
                self.logger.debug(f"🔄 Proxy {proxy.split(':')[0]} added to cooldown for {self.cooldown_seconds}s")
    
    def mark_proxy_failed(self, proxy):
        """Mark proxy as failed immediately"""
        if proxy:
            with self.lock:
                self.failed_proxies.add(proxy)
                self.logger.warning(f"❌ Proxy marked as failed: {proxy.split(':')[0]}")

class BraveDriverManager:
    """Manages Brave browser drivers with proxy authentication"""
    
    @staticmethod
    def parse_proxy_string(proxy_string):
        """Parse proxy string in format: host:port:username:password"""
        if not proxy_string:
            return None
            
        parts = proxy_string.strip().split(':')
        if len(parts) >= 4:
            return {
                'host': parts[0],
                'port': parts[1],
                'username': parts[2],
                'password': ':'.join(parts[3:])
            }
        return None
    
    @staticmethod
    def create_proxy_auth_extension(proxy_host, proxy_port, proxy_username, proxy_password):
        """Create Chrome extension for proxy authentication (working method)"""
        manifest_json = """
        {
            "version": "1.0.0",
            "manifest_version": 2,
            "name": "Proxy Auth Extension",
            "permissions": [
                "proxy",
                "tabs",
                "unlimitedStorage",
                "storage",
                "<all_urls>",
                "webRequest",
                "webRequestBlocking",
                "background",
                "management"
            ],
            "background": {
                "scripts": ["background.js"],
                "persistent": true
            }
        }
        """

        background_js = """
        console.log('Proxy Auth Extension loaded and persistent');
        
        // Store credentials globally
        var credentials = {
            username: "%s",
            password: "%s"
        };
        
        var config = {
            mode: "fixed_servers",
            rules: {
                singleProxy: {
                    scheme: "http",
                    host: "%s",
                    port: %d
                },
                bypassList: ["localhost", "127.0.0.1"]
            }
        };

        // Set proxy configuration with callback monitoring
        function setupProxy() {
            chrome.proxy.settings.set({value: config, scope: "regular"}, function() {
                if (chrome.runtime.lastError) {
                    console.error('Proxy setup error:', chrome.runtime.lastError);
                    setTimeout(setupProxy, 2000);
                } else {
                    console.log('Proxy configured successfully:', config);
                }
            });
        }
        
        setupProxy();
        
        // Monitor proxy settings and reset if changed
        setInterval(function() {
            chrome.proxy.settings.get({}, function(details) {
                if (!details.value || details.value.mode !== "fixed_servers") {
                    console.log('Proxy settings changed, restoring...');
                    setupProxy();
                } else if (details.value.rules && details.value.rules.singleProxy) {
                    var currentProxy = details.value.rules.singleProxy;
                    if (currentProxy.host !== config.rules.singleProxy.host || currentProxy.port !== config.rules.singleProxy.port) {
                        console.log('Proxy endpoint changed, restoring original...');
                        setupProxy();
                    }
                }
            });
        }, 3000);
        
        // Monitor network requests for proxy failures
        chrome.webRequest.onErrorOccurred.addListener(
            function(details) {
                if (details.error.includes('PROXY') || details.error.includes('CONNECTION')) {
                    console.log('Proxy connection error detected:', details.error);
                    setTimeout(setupProxy, 1000);
                }
            },
            {urls: ["<all_urls>"]}
        );
        
        // Monitor completed requests for proxy failures
        chrome.webRequest.onCompleted.addListener(
            function(details) {
                if (details.statusCode === 407) {
                    console.log('Proxy authentication failed (407), re-establishing...');
                    setTimeout(setupProxy, 1000);
                }
            },
            {urls: ["<all_urls>"]}
        );

        // Enhanced auth callback
        function callbackFn(details) {
            console.log('Auth required for:', details.url);
            console.log('Providing credentials for:', credentials.username);
            
            var authResponse = {
                authCredentials: {
                    username: credentials.username,
                    password: credentials.password
                }
            };
            
            console.log('Auth response sent');
            return authResponse;
        }

        // Register auth listener with error handling
        try {
            chrome.webRequest.onAuthRequired.addListener(
                callbackFn,
                {urls: ["<all_urls>"]},
                ['blocking']
            );
            console.log('Auth listener registered successfully');
        } catch(e) {
            console.error('Failed to register auth listener:', e);
        }
        
        // Keep extension alive
        setInterval(function() {
            console.log('Extension heartbeat - staying alive');
        }, 30000);
        
        console.log('Proxy Auth Extension fully initialized');
        """ % (proxy_username, proxy_password, proxy_host, proxy_port)

        # Create extension directory
        extension_dir = tempfile.mkdtemp()
        
        # Write files
        with open(os.path.join(extension_dir, "manifest.json"), "w", encoding='utf-8') as f:
            f.write(manifest_json)
        
        with open(os.path.join(extension_dir, "background.js"), "w", encoding='utf-8') as f:
            f.write(background_js)
        
        return extension_dir
    
    @staticmethod
    def create_driver_with_proxy(proxy_string, headless=False, user_agent=None, user_data_dir=None):
        """Create Brave driver with proxy authentication"""
        options = ChromeOptions()
        
        # Chrome binary — env var for Railway (Linux), falls back to standard path
        chrome_binary = os.environ.get('CHROME_BINARY', '/usr/bin/google-chrome-stable')
        options.binary_location = chrome_binary
        
        # Essential options
        options.add_argument("--disable-gpu")
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-dev-shm-usage")
        options.add_argument("--window-size=1200,800")
        options.add_argument("--disable-blink-features=AutomationControlled")
        
        # Disable WebGL to prevent error spam
        options.add_argument("--disable-webgl")
        options.add_argument("--disable-webgl2")
        options.add_argument("--disable-3d-apis")
        options.add_argument("--disable-accelerated-2d-canvas")
        
        # Suppress GPU process crash warnings
        options.add_argument("--disable-gpu-sandbox")
        options.add_argument("--disable-software-rasterizer")
        options.add_argument("--disable-features=VizDisplayCompositor")
        
        # Reduce logging
        options.add_argument("--log-level=3")
        options.add_argument("--silent")
        options.add_experimental_option('excludeSwitches', ['enable-logging'])
        
        # Use headless only when no virtual display is available (e.g. on Windows server).
        # On Railway, Xvfb sets DISPLAY so we skip --headless, allowing extensions to work.
        if headless and not os.environ.get('DISPLAY'):
            options.add_argument("--headless=new")
        
        # Extension persistence options
        options.add_argument("--disable-extensions-file-access-check")
        options.add_argument("--disable-extension-background-page-throttling")
        options.add_argument("--disable-background-timer-throttling")
        
        # Prevent auto-disable
        options.add_argument("--disable-extension-updater")
        options.add_argument("--test-type")
        
        if user_agent:
            options.add_argument(f"--user-agent={user_agent}")
        
        # Set unique user data directory to prevent conflicts between workers
        if user_data_dir:
            options.add_argument(f"--user-data-dir={user_data_dir}")
            print(f"   📁 Using unique user data directory: {user_data_dir}")
            
            # Add optimization flags for fresh temporary profiles (48% performance improvement)
            # Skip unnecessary initialization for new profiles
            options.add_argument("--no-first-run")
            options.add_argument("--disable-default-apps")
            options.add_argument("--disable-popup-blocking")
            options.add_argument("--disable-translate")
            options.add_argument("--disable-sync")
            
            # Reduce background processes and resource usage
            options.add_argument("--disable-background-networking")
            options.add_argument("--disable-background-downloads")
            options.add_argument("--disable-component-update")
            
            # Skip unnecessary checks and services for monitoring
            options.add_argument("--disable-client-side-phishing-detection")
            options.add_argument("--disable-plugins-discovery")
            options.add_argument("--disable-web-resources")
            
            # Memory and performance optimizations
            options.add_argument("--aggressive-cache-discard")
            options.add_argument("--disable-hang-monitor")
            options.add_argument("--disable-prompt-on-repost")
            
            print(f"   🚀 Added optimization flags for fresh profile")
        
        options.add_experimental_option('excludeSwitches', ['enable-automation'])
        options.add_experimental_option('useAutomationExtension', False)
        
        extension_dirs = []
        proxy_extension_dir = None
        
        # Setup proxy if provided
        if proxy_string:
            proxy_info = BraveDriverManager.parse_proxy_string(proxy_string)
            if proxy_info:
                # Create authentication extension
                proxy_extension_dir = BraveDriverManager.create_proxy_auth_extension(
                    proxy_info["host"], 
                    int(proxy_info["port"]), 
                    proxy_info["username"], 
                    proxy_info["password"]
                )
                extension_dirs.append(proxy_extension_dir)
                logging.info(f"Added proxy authentication extension: {proxy_extension_dir}")
        
        # Load all extensions if any exist
        if extension_dirs:
            extensions_str = ','.join(extension_dirs)
            options.add_argument(f'--disable-extensions-except={extensions_str}')
            options.add_argument(f'--load-extension={extensions_str}')
            logging.info(f"Loading extensions: {extensions_str}")
        
        try:
            driver = webdriver.Chrome(options=options)
            driver.set_page_load_timeout(30)
            
            # Give extensions time to initialize
            if extension_dirs:
                time.sleep(2)  # Give time for proxy extension to load
            
            return driver, proxy_extension_dir
            
        except Exception as e:
            # Cleanup on failure - only cleanup the proxy extension (AI autosolver is permanent)
            if proxy_extension_dir and os.path.exists(proxy_extension_dir):
                try:
                    import shutil
                    shutil.rmtree(proxy_extension_dir)
                except:
                    pass
            raise e
    
    @staticmethod
    def cleanup_extension(extension_dir):
        """Clean up proxy extension directory"""
        if extension_dir and os.path.exists(extension_dir):
            try:
                import shutil
                shutil.rmtree(extension_dir)
            except Exception as e:
                logging.getLogger(__name__).warning(f"Failed to cleanup extension: {e}")