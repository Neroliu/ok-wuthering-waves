"""Kuro Cloud Gaming (云·鸣潮) state machine: phone+SMS login, queue polling, and maintenance detection.

Designed for ``https://mc.kurogames.com/cloud/#/`` (and compatible URLs):
- Phone + SMS verification code login helper (never attempts to bypass CAPTCHAs;
  prompts the user to complete any graphic/slider verification manually in the live Web UI)
- Dual-stage server maintenance detection (web DOM/HTTP + in-game OCR) with confirmation
- Queue waiting with ETA logging and cancellation support
- Encrypted session snapshot backup alongside per-account persistent Playwright profiles
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from plugins.headless_cloud import CloudLoginRequiredError, ServerMaintenanceError
from plugins.headless_cloud.config_overlay import DEFAULT_MAINTENANCE_KEYWORDS, encrypt_secret
from plugins.headless_cloud.headless_browser import HeadlessBrowserCaptureMethod, sanitize_account_tag

logger = logging.getLogger("headless_cloud.kuro")

_CLICK_TEXT_JS = r"""(candidates) => {
  const isVisible = (el) => {
    if (!el) return false;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
    const r = el.getBoundingClientRect();
    return r.width > 12 && r.height > 12;
  };
  const els = Array.from(document.querySelectorAll('button, a, div, span')).filter(isVisible);
  for (const target of candidates) {
    const matched = els.find((el) => {
      const txt = (el.innerText || el.textContent || '').trim();
      return txt && txt.length <= 20 && txt.includes(target);
    });
    if (matched) {
      matched.click();
      return { clicked: true, text: (matched.innerText || '').trim() };
    }
  }
  return { clicked: false, text: '' };
}"""

H5_SDK_FRAME_URL_HINT = "usercenter.kurogames.com/pro/h5_sdk"

_INSPECT_LOGIN_JS = r"""() => {
  const result = {
    text: '',
    login_dialog_visible: false,
    login_trigger_visible: false,
    user_profile_visible: false,
    h5_sdk_phone_visible: false,
    h5_sdk_code_visible: false,
    captcha_active: false,
    captcha_box: null,
    captcha_hint: '',
    popup_blocking: false,
    popup_hint: '',
    sms_countdown: 0,
    sms_sent_toast: false,
    error_message: '',
  };
  const body = document.body;
  if (!body) return result;
  const text = body.innerText || '';
  result.text = text;

  const isVisible = (el) => {
    if (!el) return false;
    try {
      const style = window.getComputedStyle(el);
      if (!style) return false;
      if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
      const r = el.getBoundingClientRect();
      return r.width > 1 && r.height > 1;
    } catch (e) {
      return false;
    }
  };
  const textOf = (el) => ((el && (el.innerText || el.textContent)) || '').replace(/\s+/g, ' ').trim();
  const hintOf = (el) => (
    ((el && el.placeholder) || '') + ' ' +
    ((el && el.name) || '') + ' ' +
    ((el && el.getAttribute && el.getAttribute('aria-label')) || '') + ' ' +
    ((el && el.type) || '')
  ).toLowerCase();
  const classText = (el) => String((el && el.className) || '') + ' ' + String((el && el.id) || '');
  const inCaptcha = (el) => {
    let p = el;
    for (let i = 0; i < 6 && p; i += 1) {
      const c = classText(p).toLowerCase();
      if (c.indexOf('geetest') >= 0 || c.indexOf('captcha') >= 0) return true;
      p = p.parentElement;
    }
    return false;
  };
  const inDialog = (el) => {
    let p = el;
    for (let i = 0; i < 8 && p; i += 1) {
      const c = String((p && p.className) || '').toLowerCase();
      const role = String((p && p.getAttribute && p.getAttribute('role')) || '').toLowerCase();
      if (
        c.indexOf('dialog') >= 0 || c.indexOf('modal') >= 0 ||
        c.indexOf('login-form') >= 0 || c.indexOf('loginform') >= 0 ||
        c.indexOf('login-box') >= 0 || c.indexOf('loginbox') >= 0 ||
        c.indexOf('__sdk__') >= 0 ||
        role === 'dialog' || p.tagName === 'FORM'
      ) return true;
      p = p.parentElement;
    }
    return false;
  };

  // 1. Login dialog / Kuro H5 SDK anchors / phone or code entry form
  const anchorPhone = document.querySelector('#anchor-phone');
  const anchorCode = document.querySelector('#anchor-code, .__sdk__verification-code');
  result.h5_sdk_phone_visible = isVisible(anchorPhone);
  result.h5_sdk_code_visible = isVisible(anchorCode);

  const inputs = Array.from(document.querySelectorAll('input')).filter(isVisible);
  let inputHintHit = result.h5_sdk_phone_visible || result.h5_sdk_code_visible;
  if (!inputHintHit) {
    for (const el of inputs) {
      const hint = hintOf(el);
      if (
        hint.indexOf('手机') >= 0 || hint.indexOf('phone') >= 0 || hint.indexOf('tel') >= 0 ||
        hint.indexOf('mobile') >= 0 || hint.indexOf('验证码') >= 0 || hint.indexOf('code') >= 0 ||
        hint.indexOf('sms') >= 0
      ) {
        inputHintHit = true;
        break;
      }
    }
  }
  let dialogTextHit = false;
  if (!inputHintHit) {
    const containers = Array.from(document.querySelectorAll(
      'form, [role="dialog"], [class*="dialog"], [class*="modal"], [class*="login"], [class*="Login"], [class*="__sdk__"]'
    )).filter(isVisible);
    for (const c of containers) {
      const t = textOf(c);
      if (t.length > 0 && t.length <= 500 && (
        t.indexOf('获取验证码') >= 0 || t.indexOf('手机号登录') >= 0 || t.indexOf('短信登录') >= 0
      )) {
        dialogTextHit = true;
        break;
      }
    }
  }
  result.login_dialog_visible = inputHintHit || dialogTextHit;

  // 2. Top-level login trigger (not a submit button inside the login dialog)
  const triggerTexts = ['登录', '立即登录', '手机号登录', '登录/注册'];
  const clickables = Array.from(document.querySelectorAll('button, a, div, span')).filter(isVisible);
  for (const el of clickables) {
    const compact = textOf(el).replace(/\s+/g, '');
    if (!compact || compact.length > 6) continue;
    if (triggerTexts.indexOf(compact) < 0) continue;
    if (inDialog(el) || inCaptcha(el)) continue;
    if (el.id === 'anchor-login') continue;
    if (el.tagName === 'BUTTON' && String(el.type || '').toLowerCase() === 'submit') continue;
    result.login_trigger_visible = true;
    break;
  }

  // 3. Logged-in profile signals (strict: never match generic landing-page avatars)
  if (
    /1\d{2}\*{3,4}\d{4}/.test(text) ||
    /通行证\s*ID/i.test(text) ||
    text.indexOf('退出登录') >= 0 ||
    text.indexOf('切换账号') >= 0 ||
    text.indexOf('注销登录') >= 0
  ) {
    result.user_profile_visible = true;
  }

  // 4. Human verification (CAPTCHA) detection only; never solved here
  const captchaSelectors = [
    '.geetest_panel', '.geetest_box', '.geetest_widget', '.geetest_popup_box', '.geetest_window',
    '[class*="geetest"]', '[class*="captcha"]', '[id*="captcha"]', 'iframe[src*="captcha"]'
  ];
  const captchaTexts = ['请完成安全验证', '拖动滑块', '向右滑动', '安全验证', '点击图中', '图形验证码', '请按顺序点击'];
  const captchaEls = [];
  for (const sel of captchaSelectors) {
    let found = [];
    try {
      found = Array.from(document.querySelectorAll(sel));
    } catch (e) {
      found = [];
    }
    for (const el of found) {
      if (isVisible(el) && captchaEls.indexOf(el) < 0) captchaEls.push(el);
    }
  }
  let captchaTextHit = '';
  for (const t of captchaTexts) {
    if (text.indexOf(t) >= 0) {
      captchaTextHit = t;
      break;
    }
  }
  if (captchaEls.length > 0 || captchaTextHit) {
    result.captcha_active = true;
    let bestRect = null;
    let bestArea = 0;
    for (const el of captchaEls) {
      const r = el.getBoundingClientRect();
      const area = r.width * r.height;
      if (area > bestArea) {
        bestArea = area;
        bestRect = r;
      }
    }
    if (!bestRect && captchaTextHit) {
      const candidates = Array.from(document.querySelectorAll('div, section, form, p, span')).filter(isVisible);
      let smallest = 0;
      for (const el of candidates) {
        const t = textOf(el);
        if (t.length === 0 || t.length > 300 || t.indexOf(captchaTextHit) < 0) continue;
        const r = el.getBoundingClientRect();
        const area = r.width * r.height;
        if (area < 2000) continue;
        if (smallest === 0 || area < smallest) {
          smallest = area;
          bestRect = r;
        }
      }
    }
    if (bestRect) {
      result.captcha_box = {
        x: bestRect.left,
        y: bestRect.top,
        width: bestRect.width,
        height: bestRect.height,
      };
    }
    let hint = '';
    const hintSource = captchaEls.length > 0 ? textOf(captchaEls[0]) : '';
    for (const t of captchaTexts) {
      if (hintSource.indexOf(t) >= 0) {
        hint = t;
        break;
      }
    }
    if (!hint && captchaTextHit) hint = captchaTextHit;
    if (!hint && hintSource) hint = hintSource.slice(0, 60);
    result.captcha_hint = hint;
  }

  // 4.5. Dismissible fullscreen / reward / notice popup (e.g. 赠送畅玩卡 "点击空白处关闭")
  const blankCloseHints = [
    '点击空白处关闭', '点击空白区域关闭', '点击任意位置关闭',
    '点击任意处关闭', '点击屏幕关闭', '点击空白关闭', '点击任意区域关闭'
  ];
  for (const h of blankCloseHints) {
    if (text.indexOf(h) >= 0) {
      result.popup_blocking = true;
      result.popup_hint = h;
      break;
    }
  }

  // 5. SMS countdown / sent toast
  let countdown = 0;
  const cdReStrict = /^\s*(\d{1,3})\s*(?:s|S|秒)\s*$/;
  const cdReAfter = /(\d{1,3})\s*(?:s|S|秒)\s*后/;
  const cdReResend = /重新(?:获取|发送)\s*[（(]?\s*(\d{1,3})/;
  const cdReDialog = /(\d{1,3})\s*(?:s|S|秒)/;
  const shortEls = Array.from(document.querySelectorAll('button, a, span, div, p, label')).filter((el) => {
    if (!isVisible(el)) return false;
    const t = textOf(el);
    return t.length > 0 && t.length <= 30;
  });
  for (const el of shortEls) {
    const t = textOf(el);
    let m = cdReResend.exec(t) || cdReAfter.exec(t) || cdReStrict.exec(t);
    if (!m && inDialog(el)) {
      m = cdReDialog.exec(t);
    }
    if (m) {
      countdown = Math.max(countdown, parseInt(m[1], 10) || 0);
    }
  }
  result.sms_countdown = countdown;
  result.sms_sent_toast = (
    text.indexOf('验证码已发送') >= 0 || text.indexOf('发送成功') >= 0 || text.indexOf('已发送至') >= 0
  );

  // 6. Visible error message (including Kuro H5 SDK Modal.message / toast)
  const errPatterns = [
    '验证码错误', '验证码不正确', '验证码已过期', '验证码失效', '验证码无效', '手机号格式',
    '请输入正确的手机号', '请输入手机号', '请先阅读并同意', '请勾选', '操作过于频繁', '发送过于频繁',
    '发送失败', '登录失败', '请求频繁', '获取验证码失败', '网络异常'
  ];
  const toastNodes = Array.from(document.querySelectorAll(
    '.Modal-message, [class*="Modal"] [class*="message"], [class*="toast"], [class*="Toast"], [class*="alert"], [role="alert"]'
  )).filter(isVisible);
  for (const node of toastNodes) {
    const t = textOf(node);
    if (!t || t.length > 100) continue;
    for (const p of errPatterns) {
      if (t.indexOf(p) >= 0) {
        result.error_message = t.slice(0, 100);
        break;
      }
    }
    if (result.error_message) break;
  }
  if (!result.error_message) {
    const lines = text.split(/\n+/);
    for (const line of lines) {
      const clean = line.replace(/\s+/g, ' ').trim();
      if (!clean) continue;
      let hit = false;
      for (const p of errPatterns) {
        if (clean.indexOf(p) >= 0) {
          hit = true;
          break;
        }
      }
      if (hit) {
        result.error_message = clean.slice(0, 100);
        break;
      }
    }
  }
  return result;
}"""

_FILL_PHONE_JS = r"""({ phone, agree }) => {
  const isVisible = (el) => {
    if (!el) return false;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const setInputValue = (input, val) => {
    input.focus();
    const proto = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
    if (proto && proto.set) {
      proto.set.call(input, val);
    } else {
      input.value = val;
    }
    input.dispatchEvent(new Event('input', { bubbles: true }));
    input.dispatchEvent(new Event('change', { bubbles: true }));
  };
  const hintOf = (el) => (
    ((el && el.placeholder) || '') + ' ' + ((el && el.name) || '') + ' ' +
    ((el && el.getAttribute && el.getAttribute('aria-label')) || '') + ' ' + ((el && el.type) || '')
  ).toLowerCase();

  let phoneInput = document.querySelector('#anchor-phone');
  if (!isVisible(phoneInput)) {
    const inputs = Array.from(document.querySelectorAll('input')).filter(isVisible);
    phoneInput = inputs.find((el) => {
      const hint = hintOf(el);
      return hint.indexOf('手机') >= 0 || hint.indexOf('phone') >= 0 || hint.indexOf('tel') >= 0 ||
        hint.indexOf('mobile') >= 0 || hint.indexOf('账号') >= 0 || hint.indexOf('account') >= 0;
    });
  }
  if (!phoneInput) return { ok: false, stage: 'phone_input_not_found' };
  setInputValue(phoneInput, phone);

  if (agree) {
    const anchorAgree = document.querySelector('#anchor-agreement');
    if (isVisible(anchorAgree)) {
      const checked = anchorAgree.checked === true || anchorAgree.getAttribute('aria-checked') === 'true' ||
        String(anchorAgree.className || '').indexOf('checked') >= 0;
      if (!checked) {
        try { anchorAgree.click(); } catch (e) {}
      }
    } else {
      const checkboxes = Array.from(document.querySelectorAll(
        'input[type="checkbox"], [role="checkbox"], .checkbox, .agree-checkbox'
      )).filter(isVisible);
      for (const cb of checkboxes) {
        const checked = cb.checked === true || cb.getAttribute('aria-checked') === 'true' ||
          String(cb.className || '').indexOf('checked') >= 0;
        if (!checked) {
          try { cb.click(); } catch (e) {}
        }
      }
    }
  }

  if (phoneInput.value !== phone) return { ok: false, stage: 'phone_write_failed' };
  return { ok: true, stage: 'phone_filled' };
}"""

_FILL_CODE_JS = r"""(code) => {
  const isVisible = (el) => {
    if (!el) return false;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const setInputValue = (input, val) => {
    input.focus();
    const proto = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
    if (proto && proto.set) {
      proto.set.call(input, val);
    } else {
      input.value = val;
    }
    input.dispatchEvent(new Event('input', { bubbles: true }));
    input.dispatchEvent(new Event('change', { bubbles: true }));
  };
  const hintOf = (el) => (
    ((el && el.placeholder) || '') + ' ' + ((el && el.name) || '') + ' ' +
    ((el && el.getAttribute && el.getAttribute('aria-label')) || '') + ' ' + ((el && el.type) || '')
  ).toLowerCase();

  let codeInput = document.querySelector('#anchor-code, .__sdk__verification-code');
  if (!isVisible(codeInput)) {
    const inputs = Array.from(document.querySelectorAll('input')).filter(isVisible);
    codeInput = inputs.find((el) => {
      const hint = hintOf(el);
      return hint.indexOf('验证码') >= 0 || hint.indexOf('code') >= 0 || hint.indexOf('sms') >= 0 ||
        hint.indexOf('verify') >= 0;
    });
    if (!codeInput && inputs.length >= 2) {
      codeInput = inputs[1];
    }
  }
  if (!codeInput) return { ok: false, stage: 'code_input_not_found' };
  setInputValue(codeInput, code);
  if (codeInput.value !== code) return { ok: false, stage: 'code_write_failed' };
  return { ok: true, stage: 'code_filled' };
}"""

_CLICK_SEND_CODE_JS = r"""() => {
  const isVisible = (el) => {
    if (!el) return false;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const textOf = (el) => ((el && (el.innerText || el.textContent)) || '').replace(/\s+/g, ' ').trim();
  const anchorBtn = document.querySelector('#anchor-get-code');
  if (isVisible(anchorBtn)) {
    try {
      anchorBtn.click();
      return { clicked: true, text: textOf(anchorBtn) || '#anchor-get-code' };
    } catch (e) {
      return { clicked: false, text: '#anchor-get-code' };
    }
  }
  const targets = ['获取验证码', '发送验证码', '重新获取', '重新发送'];
  const els = Array.from(document.querySelectorAll('button, div, span, a')).filter(isVisible);
  for (const t of targets) {
    const btn = els.find((el) => {
      const txt = textOf(el);
      return txt.length > 0 && txt.length <= 16 && txt.indexOf(t) >= 0;
    });
    if (btn) {
      try {
        btn.click();
      } catch (e) {
        return { clicked: false, text: t };
      }
      return { clicked: true, text: t };
    }
  }
  return { clicked: false, text: '' };
}"""

_CLICK_LOGIN_SUBMIT_JS = r"""({ agree }) => {
  const isVisible = (el) => {
    if (!el) return false;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const textOf = (el) => ((el && (el.innerText || el.textContent)) || '').replace(/\s+/g, ' ').trim();
  const inCaptcha = (el) => {
    let p = el;
    for (let i = 0; i < 6 && p; i += 1) {
      const c = (String((p && p.className) || '') + ' ' + String((p && p.id) || '')).toLowerCase();
      if (c.indexOf('geetest') >= 0 || c.indexOf('captcha') >= 0) return true;
      p = p.parentElement;
    }
    return false;
  };
  const inDialog = (el) => {
    let p = el;
    for (let i = 0; i < 8 && p; i += 1) {
      const c = String((p && p.className) || '').toLowerCase();
      const role = String((p && p.getAttribute && p.getAttribute('role')) || '').toLowerCase();
      if (
        c.indexOf('dialog') >= 0 || c.indexOf('modal') >= 0 ||
        c.indexOf('login-form') >= 0 || c.indexOf('loginform') >= 0 ||
        c.indexOf('login-box') >= 0 || c.indexOf('loginbox') >= 0 ||
        c.indexOf('__sdk__') >= 0 ||
        role === 'dialog' || p.tagName === 'FORM'
      ) return true;
      p = p.parentElement;
    }
    return false;
  };
  if (agree) {
    const anchorAgree = document.querySelector('#anchor-agreement');
    if (isVisible(anchorAgree)) {
      const checked = anchorAgree.checked === true || anchorAgree.getAttribute('aria-checked') === 'true' ||
        String(anchorAgree.className || '').indexOf('checked') >= 0;
      if (!checked) {
        try { anchorAgree.click(); } catch (e) {}
      }
    } else {
      const boxes = Array.from(document.querySelectorAll(
        'input[type="checkbox"], [role="checkbox"], .checkbox, .agree-checkbox'
      )).filter(isVisible);
      for (const cb of boxes) {
        const checked = cb.checked === true || cb.getAttribute('aria-checked') === 'true' ||
          String(cb.className || '').indexOf('checked') >= 0;
        if (!checked) {
          try { cb.click(); } catch (e) {}
        }
      }
    }
  }
  const anchorLogin = document.querySelector('#anchor-login');
  if (isVisible(anchorLogin)) {
    try {
      anchorLogin.click();
      return { ok: true, clicked: true, text: textOf(anchorLogin) || '#anchor-login' };
    } catch (e) {
      return { ok: false, clicked: false, text: '#anchor-login' };
    }
  }
  const targets = ['登录', '立即登录', '登 录', '登录/注册', '确认登录'];
  const allEls = Array.from(document.querySelectorAll('button, a, div, span')).filter((el) => isVisible(el) && !inCaptcha(el));
  const dialogEls = allEls.filter((el) => inDialog(el) || (el.tagName === 'BUTTON' && String(el.type || '').toLowerCase() === 'submit'));
  const groups = dialogEls.length > 0 ? [dialogEls, allEls] : [allEls];
  for (const els of groups) {
    for (const t of targets) {
      const btn = els.find((el) => textOf(el) === t);
      if (btn) {
        try {
          btn.click();
        } catch (e) {
          return { ok: false, clicked: false, text: t };
        }
        return { ok: true, clicked: true, text: t };
      }
    }
  }
  return { ok: false, clicked: false, text: '' };
}"""

_CLICK_CAPTCHA_REFRESH_JS = r"""() => {
  const isVisible = (el) => {
    if (!el) return false;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const textOf = (el) => ((el && (el.innerText || el.textContent)) || '').replace(/\s+/g, ' ').trim();
  const selectors = [
    '.geetest_refresh', '[class*="refresh"]', '[aria-label*="刷新"]', '[title*="刷新"]'
  ];
  for (const sel of selectors) {
    let els = [];
    try {
      els = Array.from(document.querySelectorAll(sel)).filter(isVisible);
    } catch (e) {
      els = [];
    }
    for (const el of els) {
      try {
        el.click();
        return { clicked: true, text: textOf(el) || sel };
      } catch (e) {}
    }
  }
  const clickables = Array.from(document.querySelectorAll('button, a, div, span, i')).filter(isVisible);
  for (const el of clickables) {
    const t = textOf(el);
    if (t.length > 0 && t.length <= 8 && (t.indexOf('换一张') >= 0 || t.indexOf('刷新') >= 0)) {
      try {
        el.click();
        return { clicked: true, text: t };
      } catch (e) {}
    }
  }
  return { clicked: false, text: '' };
}"""

_DISMISS_POPUP_JS = r"""() => {
  const isVisible = (el) => {
    if (!el) return false;
    try {
      const style = window.getComputedStyle(el);
      if (!style) return false;
      if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
      const r = el.getBoundingClientRect();
      return r.width > 4 && r.height > 4;
    } catch (e) {
      return false;
    }
  };
  const textOf = (el) => ((el && (el.innerText || el.textContent)) || '').replace(/\s+/g, ' ').trim();
  const forbidden = ['退出游戏', '退出登录', '注销', '取消排队', '退出排队'];
  const isForbidden = (txt) => forbidden.some((w) => txt.indexOf(w) >= 0);

  // 0. Never dismiss the "排队模式偏好" modal via generic close icon — handled separately by selecting 排队速度优先
  const bodyText = (document.body && document.body.innerText) || '';
  if (
    bodyText.indexOf('排队模式偏好') >= 0 ||
    (bodyText.indexOf('排队速度优先') >= 0 && bodyText.indexOf('游戏体验优先') >= 0)
  ) {
    return { dismissed: false, method: 'queue_pref_skip', hint: '排队模式偏好' };
  }

  // 1. If a "点击空白处关闭" / fullscreen overlay mask exists, try clicking its backdrop or close icon
  const blankHints = [
    '点击空白处关闭', '点击空白区域关闭', '点击任意位置关闭',
    '点击任意处关闭', '点击屏幕关闭', '点击空白关闭', '点击任意区域关闭'
  ];
  const matchedBlank = blankHints.find((h) => bodyText.indexOf(h) >= 0) || '';
  if (matchedBlank) {
    const maskSelectors = [
      '.van-overlay', '.el-overlay', '.ant-modal-wrap', '.modal-mask', '.dialog-mask',
      '[class*="mask"]', '[class*="overlay"]', '[class*="backdrop"]', '[class*="modal"]'
    ];
    for (const sel of maskSelectors) {
      let els = [];
      try {
        els = Array.from(document.querySelectorAll(sel)).filter(isVisible);
      } catch (e) {
        els = [];
      }
      for (const el of els) {
        const r = el.getBoundingClientRect();
        if (r.width >= window.innerWidth * 0.6 && r.height >= window.innerHeight * 0.6) {
          try {
            el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, clientX: 40, clientY: 40 }));
            return { dismissed: true, method: 'mask_click', hint: matchedBlank };
          } catch (e) {}
        }
      }
    }
  }

  // 2. Click explicit safe dismissal buttons inside modals/dialogs
  const safeTexts = ['我知道了', '下次再说', '暂不开启', '不再提示', '同意并继续', '跳过引导'];
  const clickables = Array.from(document.querySelectorAll('button, a, div, span')).filter(isVisible);
  for (const target of safeTexts) {
    const matched = clickables.find((el) => {
      const txt = textOf(el);
      return txt && txt.length <= 16 && txt.indexOf(target) >= 0 && !isForbidden(txt);
    });
    if (matched) {
      try {
        matched.click();
        return { dismissed: true, method: 'button_text', hint: textOf(matched) };
      } catch (e) {}
    }
  }

  // 3. Click visible close '×' button ONLY when inside a modal/popup/guide container (never inside login/captcha)
  const closeSelectors = [
    '.guide-close-btn__x', '.van-dialog__close', '.el-dialog__close',
    '[class*="modal"] [class*="close"]', '[class*="dialog"] [class*="close"]',
    '[class*="popup"] [class*="close"]', '[class*="guide"] [class*="close"]',
    '[aria-label="关闭"]', '[aria-label="Close"]'
  ];
  for (const sel of closeSelectors) {
    let els = [];
    try {
      els = Array.from(document.querySelectorAll(sel)).filter(isVisible);
    } catch (e) {
      els = [];
    }
    for (const el of els) {
      let skip = false;
      let p = el;
      for (let i = 0; i < 6 && p; i += 1) {
        const c = (String(p.className || '') + ' ' + String(p.id || '')).toLowerCase();
        if (c.indexOf('login') >= 0 || c.indexOf('geetest') >= 0 || c.indexOf('captcha') >= 0 || c.indexOf('__sdk__') >= 0) {
          skip = true;
          break;
        }
        p = p.parentElement;
      }
      if (skip) continue;
      const txt = textOf(el);
      if (isForbidden(txt)) continue;
      try {
        el.click();
        return { dismissed: true, method: 'close_icon', hint: sel };
      } catch (e) {}
    }
  }

  return { dismissed: false, method: '', hint: matchedBlank };
}"""

_CLICK_QUEUE_PREF_OPTION_JS = r"""() => {
  const isVisible = (el) => {
    if (!el) return false;
    try {
      const style = window.getComputedStyle(el);
      if (!style) return false;
      if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
      const r = el.getBoundingClientRect();
      return r.width > 8 && r.height > 8;
    } catch (e) {
      return false;
    }
  };
  const textOf = (el) => ((el && (el.innerText || el.textContent)) || '').replace(/\s+/g, ' ').trim();
  const candidates = Array.from(document.querySelectorAll('label, button, li, div, span, p')).filter((el) => {
    if (!isVisible(el)) return false;
    const t = textOf(el);
    return t.length > 0 && t.length <= 120 && t.indexOf('排队速度优先') >= 0 && t.indexOf('游戏体验优先') < 0;
  });
  if (candidates.length === 0) {
    return { clicked: false, text: '' };
  }
  candidates.sort((a, b) => {
    const ra = a.getBoundingClientRect();
    const rb = b.getBoundingClientRect();
    return (ra.width * ra.height) - (rb.width * rb.height);
  });
  const target = candidates[0];
  try {
    target.click();
    const radio = target.querySelector('input[type="radio"], [role="radio"]');
    if (radio && radio !== target && isVisible(radio)) {
      const checked = radio.checked === true || radio.getAttribute('aria-checked') === 'true';
      if (!checked) {
        try { radio.click(); } catch (e) {}
      }
    }
    return { clicked: true, text: textOf(target).slice(0, 60) };
  } catch (e) {
    return { clicked: false, text: '' };
  }
}"""

_CLICK_QUEUE_PREF_CONFIRM_JS = r"""() => {
  const isVisible = (el) => {
    if (!el) return false;
    try {
      const style = window.getComputedStyle(el);
      if (!style) return false;
      if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
      const r = el.getBoundingClientRect();
      return r.width > 8 && r.height > 8;
    } catch (e) {
      return false;
    }
  };
  const textOf = (el) => ((el && (el.innerText || el.textContent)) || '').replace(/\s+/g, ' ').trim();
  const confirmTexts = [
    '确定', '确认', '保存', '确认选择', '确定选择', '确定并进入',
    '开始排队', '确认并排队', '立即进入', '进入游戏', '好的', '我知道了'
  ];
  const inPrefModal = (el) => {
    let p = el;
    for (let i = 0; i < 8 && p; i += 1) {
      const t = textOf(p);
      if (t.indexOf('排队模式偏好') >= 0 || (t.indexOf('排队速度优先') >= 0 && t.indexOf('游戏体验优先') >= 0)) {
        return true;
      }
      p = p.parentElement;
    }
    return false;
  };
  const allEls = Array.from(document.querySelectorAll('button, a, div, span')).filter((el) => {
    if (!isVisible(el)) return false;
    const t = textOf(el);
    return t.length > 0 && t.length <= 12 && t.indexOf('取消') < 0 && t.indexOf('退出') < 0;
  });
  const modalEls = allEls.filter(inPrefModal);
  const groups = modalEls.length > 0 ? [modalEls, allEls] : [allEls];
  for (const els of groups) {
    for (const target of confirmTexts) {
      const matched = els.find((el) => textOf(el) === target);
      if (matched) {
        try {
          matched.click();
          return { clicked: true, text: target };
        } catch (e) {}
      }
    }
  }
  return { clicked: false, text: '' };
}"""

_CLICK_CLOUD_EXIT_JS = r"""() => {
  const isVisible = (el) => {
    if (!el) return false;
    try {
      const style = window.getComputedStyle(el);
      if (!style) return false;
      if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
      const r = el.getBoundingClientRect();
      return r.width > 8 && r.height > 8;
    } catch (e) {
      return false;
    }
  };
  const textOf = (el) => ((el && (el.innerText || el.textContent)) || '').replace(/\s+/g, ' ').trim();
  const inErrorModal = (el) => {
    let p = el;
    for (let i = 0; i < 8 && p; i += 1) {
      const t = textOf(p);
      if (
        t.indexOf('云服务连接失败') >= 0 || t.indexOf('服务连接失败') >= 0 ||
        t.indexOf('云游戏连接失败') >= 0 || t.indexOf('连接已断开') >= 0 ||
        t.indexOf('已断开连接') >= 0 || t.indexOf('长时间未操作') >= 0 ||
        t.indexOf('连接失败') >= 0 || t.indexOf('连接超时') >= 0 ||
        t.indexOf('断开连接') >= 0
      ) {
        return true;
      }
      p = p.parentElement;
    }
    return false;
  };
  const targets = ['退出游戏', '重新连接', '返回首页', '重新进入', '确定', '确认'];
  const allEls = Array.from(document.querySelectorAll('button, a, div, span')).filter((el) => {
    if (!isVisible(el)) return false;
    const t = textOf(el);
    return t.length > 0 && t.length <= 12;
  });
  const modalEls = allEls.filter(inErrorModal);
  const groups = modalEls.length > 0 ? [modalEls, allEls] : [allEls];
  for (const els of groups) {
    for (const target of targets) {
      const matched = els.find((el) => textOf(el) === target);
      if (matched) {
        try {
          matched.click();
          return { clicked: true, text: target };
        } catch (e) {}
      }
    }
  }
  return { clicked: false, text: '' };
}"""


_CLOUD_DISCONNECT_STRONG_HINTS = (
    "云服务连接失败",
    "服务连接失败",
    "云游戏连接失败",
    "连接云服务失败",
    "连接已断开",
    "已断开连接",
    "网络已断开",
    "长时间未操作",
    "重连失败",
)

_CLOUD_DISCONNECT_SOFT_HINTS = (
    "连接失败",
    "连接超时",
    "连接异常",
    "断开连接",
)

_CLOUD_DISCONNECT_ACTION_HINTS = (
    "退出游戏",
    "重新连接",
    "返回首页",
    "重新进入",
)


def detect_cloud_disconnect_modal(text: str) -> str:
    """Return matched cloud-service disconnect/failure hint when an error popup requires exiting and re-entering."""
    if not text:
        return ""
    for hint in _CLOUD_DISCONNECT_STRONG_HINTS:
        if hint in text:
            return hint
    has_action = any(act in text for act in _CLOUD_DISCONNECT_ACTION_HINTS)
    if has_action:
        for hint in _CLOUD_DISCONNECT_SOFT_HINTS:
            if hint in text:
                return hint
    return ""


_BLANK_CLOSE_HINTS = (
    "点击空白处关闭",
    "点击空白区域关闭",
    "点击任意位置关闭",
    "点击任意处关闭",
    "点击屏幕关闭",
    "点击空白关闭",
    "点击任意区域关闭",
)

_QUEUE_PROMO_EXCLUDE = (
    "免排队",
    "无需排队",
    "告别排队",
    "排队模式偏好",
    "排队速度优先",
    "游戏体验优先",
    "畅玩卡",
    "快速通道",
    "加速通道",
    "专属通道",
    "特权",
    "权益",
    "赠送",
    "开通",
    "购买",
    "续费",
    "会员",
)

_QUEUE_ACTIVE_PATTERNS = (
    re.compile(r"(?<!免)(?<!无需)(?<!告别)(?:正在排队中?|排队中)"),
    re.compile(r"当前排队(?:人数|位置|第)?\s*[:：]?\s*\d+"),
    re.compile(r"当前排队中"),
    re.compile(r"前方(?:还有|排队)\s*\d+\s*人"),
    re.compile(r"预计(?:还需|需要)?等待\s*[\d~～\-]+\s*(?:分钟|小时|秒)"),
    re.compile(r"预估排队时间"),
    re.compile(r"排队(?:位置|进度|号|序号)\s*[:：]?\s*\d+"),
)


def detect_blocking_popup_hint(text: str) -> str:
    """Return the matched dismiss-by-blank-area hint if a fullscreen popup is visible."""
    if not text:
        return ""
    for hint in _BLANK_CLOSE_HINTS:
        if hint in text:
            return hint
    return ""


def detect_queue_preference_modal(text: str) -> bool:
    """Return True if Kuro Cloud's '排队模式偏好' dialog (游戏体验优先 / 排队速度优先) is visible."""
    if not text:
        return False
    return "排队模式偏好" in text or ("排队速度优先" in text and "游戏体验优先" in text)


def extract_strict_queue_info(text: str) -> str:
    """Return the real active queue status line, or ``''`` if the page is NOT genuinely queuing.

    Explicitly ignores fullscreen gift/reward popups (e.g. 赠送畅玩卡 '点击空白处关闭'),
    queue preference dialogs ('排队模式偏好'), and promotional copy about fast-track benefits.
    """
    if not text or not text.strip():
        return ""
    if (
        detect_blocking_popup_hint(text)
        or detect_queue_preference_modal(text)
        or detect_cloud_disconnect_modal(text)
    ):
        return ""
    for raw_line in text.splitlines():
        line = re.sub(r"\s+", " ", raw_line).strip()
        if not line or len(line) > 160:
            continue
        if any(ex in line for ex in _QUEUE_PROMO_EXCLUDE):
            continue
        if any(pat.search(line) for pat in _QUEUE_ACTIVE_PATTERNS):
            return line[:120]
    return ""


def match_maintenance_text(text: str, keywords: list[str] | None = None) -> str | None:
    """Return a concise excerpt if ``text`` clearly indicates server maintenance."""
    if not text:
        return None
    kws = keywords or DEFAULT_MAINTENANCE_KEYWORDS
    lowered = text.lower()
    for kw in kws:
        kw_clean = (kw or "").strip()
        if not kw_clean:
            continue
        if kw_clean.lower() in lowered:
            # Extract surrounding context line(s) for readable notification
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            matched_lines = [ln for ln in lines if kw_clean.lower() in ln.lower()]
            excerpt = " | ".join(matched_lines[:3]) if matched_lines else kw_clean
            return excerpt[:260]
    return None


class KuroCloudManager:
    """High-level manager for Kuro Cloud Gaming page state, SMS login, queue, and maintenance."""

    def __init__(
        self,
        capture_getter: Callable[[], HeadlessBrowserCaptureMethod | None],
        settings_getter: Callable[[], dict[str, Any]],
        llm_vision_getter: Callable[[], Any] | None = None,
        logs_dir: str | Path = "logs",
        sessions_dir: str | Path = "configs/cloud_sessions",
        key_path: str | Path | None = None,
    ):
        self._capture_getter = capture_getter
        self._settings_getter = settings_getter
        self._llm_vision_getter = llm_vision_getter
        self.logs_dir = Path(logs_dir)
        self.sessions_dir = Path(sessions_dir)
        self.key_path = Path(key_path) if key_path is not None else self.sessions_dir.parent / ".headless_cloud.key"

        self._lock = threading.Lock()
        self.state: str = "stopped"
        self.queue_info: str = ""
        self.maintenance_info: dict[str, Any] | None = None
        self._ocr_maintenance_hits: int = 0
        self.logged_in: bool = False

    def _capture(self) -> HeadlessBrowserCaptureMethod | None:
        return self._capture_getter()

    def _maintenance_cfg(self) -> dict[str, Any]:
        return dict(self._settings_getter().get("maintenance") or {})

    def reset_maintenance(self) -> None:
        with self._lock:
            self.maintenance_info = None
            self._ocr_maintenance_hits = 0
            if self.state == "maintenance":
                self.state = "stopped"

    def get_status(self) -> dict[str, Any]:
        cap = self._capture()
        connected = bool(cap and cap.connected())
        with self._lock:
            current_state = self.state
            if not connected and current_state != "maintenance":
                current_state = "stopped"
            return {
                "state": current_state,
                "connected": connected,
                "logged_in": bool(self.logged_in) if connected else False,
                "url": cap.get_current_url() if connected else "",
                "frame_source": cap.frame_source if connected else "none",
                "queue_info": self.queue_info,
                "maintenance": self.maintenance_info,
            }

    def _eval_frames(
        self,
        cap: HeadlessBrowserCaptureMethod,
        script: str,
        arg: Any = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Evaluate ``script`` on every frame, returning results plus frame offsets.

        Falls back to a single top-level ``evaluate_js`` when the capture backend has
        no ``evaluate_all_frames`` support. The boolean flags whether cross-frame
        evaluation was actually available.
        """
        frames: list[dict[str, Any]] = []
        all_frames_fn = getattr(cap, "evaluate_all_frames", None)
        if callable(all_frames_fn):
            try:
                try:
                    raw = all_frames_fn(script, arg)
                except TypeError:
                    raw = all_frames_fn(script)
            except Exception as e:  # pragma: no cover - backend specific
                logger.debug("evaluate_all_frames failed: %s", e)
                raw = None
            else:
                for item in raw or []:
                    if not isinstance(item, dict):
                        continue
                    offset = item.get("offset") or [0, 0]
                    try:
                        ox = float(offset[0])
                        oy = float(offset[1])
                    except (TypeError, ValueError, IndexError):
                        ox = 0.0
                        oy = 0.0
                    frames.append({
                        "url": str(item.get("url") or ""),
                        "result": item.get("result"),
                        "offset": [ox, oy],
                    })
                return frames, True

        try:
            result = cap.evaluate_js(script, arg)
        except TypeError:
            try:
                result = cap.evaluate_js(script)
            except Exception as e:  # pragma: no cover - backend specific
                logger.debug("evaluate_js failed: %s", e)
                result = None
        except Exception as e:  # pragma: no cover - backend specific
            logger.debug("evaluate_js failed: %s", e)
            result = None
        frames.append({"url": "", "result": result, "offset": [0.0, 0.0]})
        return frames, False

    def _click_text_frames(self, cap: HeadlessBrowserCaptureMethod, candidates: list[str]) -> dict[str, Any] | None:
        frames, _ = self._eval_frames(cap, _CLICK_TEXT_JS, candidates)
        for frame in frames:
            res = frame.get("result")
            if isinstance(res, dict) and res.get("clicked"):
                return res
        return None

    def inspect_login_state(self) -> dict[str, Any]:
        """Cross-frame login probe with a strict logged-in verdict.

        Page copy such as ``开始游戏`` / ``进入游戏`` / ``云游戏时长`` or generic avatars
        never implies a login by itself. Login is only accepted when the page is
        actually streaming or queuing, or when no login dialog/trigger is visible and
        the real Kuro Pinia SDK token (``has_sdk_token == True``) is present.
        """
        captcha_default = {"active": False, "box": None, "hint": ""}
        cap = self._capture()
        if cap is None or not cap.connected():
            with self._lock:
                self.logged_in = False
            return {
                "logged_in": False,
                "state": "stopped",
                "captcha_required": False,
                "captcha": dict(captcha_default),
                "sms_countdown": 0,
                "sms_sent_toast": False,
                "error_message": "",
                "login_dialog_visible": False,
                "login_trigger_visible": False,
                "user_profile_visible": False,
                "auth_token_present": False,
                "has_sdk_token": False,
                "cuid": "",
                "h5_sdk_frame_present": False,
                "h5_sdk_phone_visible": False,
                "h5_sdk_code_visible": False,
                "popup_blocking": False,
                "popup_hint": "",
                "text": "",
                "video_live": False,
                "in_queue": False,
                "page_kind": "unknown",
                "message": "无头浏览器未启动",
            }

        frames, used_all_frames = self._eval_frames(cap, _INSPECT_LOGIN_JS)

        text_parts: list[str] = []
        login_dialog_visible = False
        login_trigger_visible = False
        user_profile_visible = False
        h5_sdk_frame_present = False
        h5_sdk_phone_visible = False
        h5_sdk_code_visible = False
        popup_blocking = False
        popup_hint = ""
        captcha_active = False
        captcha_hint = ""
        captcha_box: dict[str, float] | None = None
        captcha_area = 0.0
        sms_countdown = 0
        sms_sent_toast = False
        error_message = ""

        for frame in frames:
            frame_url = str(frame.get("url") or "").lower()
            if H5_SDK_FRAME_URL_HINT in frame_url:
                h5_sdk_frame_present = True
            res = frame.get("result")
            if not isinstance(res, dict):
                continue
            frame_text = res.get("text") or ""
            if isinstance(frame_text, str) and frame_text:
                text_parts.append(frame_text)
            login_dialog_visible = login_dialog_visible or bool(res.get("login_dialog_visible"))
            login_trigger_visible = login_trigger_visible or bool(res.get("login_trigger_visible"))
            user_profile_visible = user_profile_visible or bool(res.get("user_profile_visible"))
            h5_sdk_phone_visible = h5_sdk_phone_visible or bool(res.get("h5_sdk_phone_visible"))
            h5_sdk_code_visible = h5_sdk_code_visible or bool(res.get("h5_sdk_code_visible"))
            if res.get("popup_blocking"):
                popup_blocking = True
                if not popup_hint:
                    ph = res.get("popup_hint") or ""
                    if isinstance(ph, str) and ph.strip():
                        popup_hint = ph.strip()[:80]
            captcha_active = captcha_active or bool(res.get("captcha_active"))
            if not captcha_hint:
                hint = res.get("captcha_hint") or ""
                if isinstance(hint, str) and hint.strip():
                    captcha_hint = hint.strip()[:100]
            try:
                countdown = int(res.get("sms_countdown") or 0)
            except (TypeError, ValueError):
                countdown = 0
            sms_countdown = max(sms_countdown, countdown)
            sms_sent_toast = sms_sent_toast or bool(res.get("sms_sent_toast"))
            if not error_message:
                err = res.get("error_message") or ""
                if isinstance(err, str) and err.strip():
                    error_message = err.strip()[:100]
            box = res.get("captcha_box")
            if isinstance(box, dict):
                try:
                    bx = float(box.get("x", 0.0))
                    by = float(box.get("y", 0.0))
                    bw = float(box.get("width", 0.0))
                    bh = float(box.get("height", 0.0))
                except (TypeError, ValueError):
                    bw = bh = 0.0
                    bx = by = 0.0
                if bw > 0 and bh > 0:
                    offset = frame.get("offset") or [0.0, 0.0]
                    bx += float(offset[0])
                    by += float(offset[1])
                    area = bw * bh
                    if captcha_box is None or area > captcha_area:
                        captcha_area = area
                        captcha_box = {"x": bx, "y": by, "width": bw, "height": bh}

        if h5_sdk_phone_visible or h5_sdk_code_visible:
            login_dialog_visible = True

        if not used_all_frames and not "".join(text_parts).strip():
            visible_fn = getattr(cap, "get_visible_text", None)
            if callable(visible_fn):
                try:
                    visible = visible_fn() or ""
                except Exception as e:  # pragma: no cover - backend specific
                    logger.debug("get_visible_text failed: %s", e)
                    visible = ""
                if isinstance(visible, str) and visible:
                    text_parts.append(visible)

        merged_text = "\n".join(text_parts)
        text_popup_hint = detect_blocking_popup_hint(merged_text)
        if text_popup_hint:
            popup_blocking = True
            if not popup_hint:
                popup_hint = text_popup_hint
        queue_pref_modal = detect_queue_preference_modal(merged_text)
        cloud_error_hint = detect_cloud_disconnect_modal(merged_text)
        cloud_error_modal = bool(cloud_error_hint)

        has_sdk_token = False
        cuid = ""
        signals_fn = getattr(cap, "get_auth_signals", None)
        if callable(signals_fn):
            try:
                signals = signals_fn() or {}
            except Exception as e:  # pragma: no cover - backend specific
                logger.debug("get_auth_signals failed: %s", e)
                signals = {}
            if isinstance(signals, dict):
                cuid = str(signals.get("cuid") or "")
                if "has_sdk_token" in signals:
                    has_sdk_token = bool(signals.get("has_sdk_token"))
                else:
                    has_sdk_token = bool(
                        signals.get("has_token")
                        or signals.get("token_present")
                        or signals.get("authenticated")
                    )

        auth_token_present = bool(has_sdk_token)
        if has_sdk_token and "进入游戏" in merged_text:
            user_profile_visible = True

        video_live = False
        video_fn = getattr(cap, "has_live_webrtc_video", None)
        if callable(video_fn):
            try:
                video_live = bool(video_fn())
            except Exception as e:  # pragma: no cover - backend specific
                logger.debug("has_live_webrtc_video failed: %s", e)
                video_live = False

        page_kind = self._classify_page_text(merged_text)
        queue_info = "" if (popup_blocking or queue_pref_modal or cloud_error_modal) else self._extract_queue_info(merged_text)
        in_queue = bool(queue_info) and not popup_blocking and not queue_pref_modal and not cloud_error_modal and not video_live

        if video_live or in_queue:
            logged_in = True
        elif not has_sdk_token:
            # Strict rule: without a real Pinia sdkLoginInfo token+cuid, lobby copy never counts as logged in
            logged_in = False
        else:
            logged_in = (
                not login_dialog_visible
                and not login_trigger_visible
                and has_sdk_token
            )

        with self._lock:
            self.logged_in = bool(logged_in)
            current_state = self.state

        if cloud_error_modal:
            computed_state = "disconnected"
        elif video_live:
            computed_state = "in_game"
        elif in_queue:
            computed_state = "in_queue"
        elif logged_in:
            computed_state = "logged_in_lobby"
        elif current_state in ("maintenance", "disconnected"):
            computed_state = current_state
        elif page_kind == "disconnected":
            computed_state = "disconnected"
        else:
            computed_state = "need_login"

        return {
            "logged_in": bool(logged_in),
            "state": computed_state,
            "captcha_required": captcha_active,
            "captcha": {
                "active": bool(captcha_active),
                "box": captcha_box,
                "hint": captcha_hint,
            },
            "sms_countdown": int(sms_countdown),
            "sms_sent_toast": bool(sms_sent_toast),
            "error_message": error_message,
            "login_dialog_visible": bool(login_dialog_visible),
            "login_trigger_visible": bool(login_trigger_visible),
            "user_profile_visible": bool(user_profile_visible),
            "auth_token_present": bool(auth_token_present),
            "has_sdk_token": bool(has_sdk_token),
            "cuid": cuid,
            "h5_sdk_frame_present": bool(h5_sdk_frame_present),
            "h5_sdk_phone_visible": bool(h5_sdk_phone_visible),
            "h5_sdk_code_visible": bool(h5_sdk_code_visible),
            "popup_blocking": bool(popup_blocking),
            "popup_hint": popup_hint,
            "queue_pref_modal": bool(queue_pref_modal),
            "cloud_error_modal": bool(cloud_error_modal),
            "cloud_error_hint": cloud_error_hint,
            "queue_info": queue_info,
            "text": merged_text,
            "video_live": bool(video_live),
            "in_queue": bool(in_queue),
            "page_kind": page_kind,
        }

    def inspect_state(self, *, check_maintenance: bool = True) -> dict[str, Any]:
        """Inspect live browser DOM/video state and update internal state machine."""
        cap = self._capture()
        if cap is None or not cap.connected():
            with self._lock:
                if self.state != "maintenance":
                    self.state = "stopped"
                self.logged_in = False
            return self.get_status()

        if check_maintenance:
            maint = self.check_web_maintenance(confirm=False)
            if maint:
                with self._lock:
                    self.state = "maintenance"
                return self.get_status()

        st = self.inspect_login_state()
        if st.get("cloud_error_modal"):
            new_state = "disconnected"
            queue_excerpt = ""
        elif st["video_live"]:
            new_state = "in_game"
            queue_excerpt = ""
        elif st["in_queue"]:
            new_state = "in_queue"
            queue_excerpt = st.get("queue_info") or ""
        elif st["logged_in"]:
            new_state = "logged_in_lobby"
            queue_excerpt = ""
        elif st["page_kind"] == "disconnected":
            new_state = "disconnected"
            queue_excerpt = ""
        else:
            new_state = "need_login"
            queue_excerpt = ""

        with self._lock:
            if new_state == "need_login" and self.state in ("maintenance", "disconnected"):
                pass
            else:
                self.state = new_state
                self.queue_info = queue_excerpt
            self.logged_in = bool(st["logged_in"])
        out = self.get_status()
        out["popup_blocking"] = bool(st.get("popup_blocking"))
        out["popup_hint"] = str(st.get("popup_hint") or "")
        out["queue_pref_modal"] = bool(st.get("queue_pref_modal"))
        out["cloud_error_modal"] = bool(st.get("cloud_error_modal"))
        out["cloud_error_hint"] = str(st.get("cloud_error_hint") or "")
        return out

    @staticmethod
    def _classify_page_text(text: str) -> str:
        if not text or not text.strip():
            return "unknown"
        if detect_cloud_disconnect_modal(text):
            return "disconnected"
        if detect_queue_preference_modal(text):
            return "queue_pref_modal"
        if detect_blocking_popup_hint(text):
            return "popup_blocking"
        if extract_strict_queue_info(text):
            return "in_queue"
        if any(k in text for k in ("连接已断开", "已断开连接", "长时间未操作", "重新连接", "退出游戏")):
            return "disconnected"
        if any(k in text for k in ("获取验证码", "手机号登录", "请输入手机号", "短信登录", "登录/注册")):
            return "need_login"
        if any(k in text for k in ("开始游戏", "进入游戏", "云游戏时长", "立即畅玩", "启动游戏")):
            return "logged_in_lobby"
        return "unknown"

    @staticmethod
    def _extract_queue_info(text: str) -> str:
        return extract_strict_queue_info(text)

    def check_web_maintenance(self, *, confirm: bool = True) -> str | None:
        """Detect cloud platform maintenance via HTTP 5xx or visible page text (with confirmation)."""
        mcfg = self._maintenance_cfg()
        if not mcfg.get("enabled", True):
            return None
        cap = self._capture()
        if cap is None or not cap.connected():
            return None

        keywords = list(mcfg.get("keywords") or DEFAULT_MAINTENANCE_KEYWORDS)
        confirm_checks = max(1, int(mcfg.get("confirm_checks", 2))) if confirm else 1
        confirm_interval = max(0.2, float(mcfg.get("confirm_interval", 2.0)))

        hits = 0
        last_excerpt = ""
        for idx in range(confirm_checks):
            excerpt = None
            http_err = cap.last_http_error
            if http_err and (time.monotonic() - http_err[2]) < 30.0:
                excerpt = f"云游戏服务返回 HTTP {http_err[0]} ({http_err[1]})"
            else:
                text = cap.get_visible_text()
                excerpt = match_maintenance_text(text, keywords)
                # Optional multimodal LLM verification when text looks suspicious
                if excerpt is None and text and ("维护" in text or "停服" in text):
                    excerpt = self._llm_verify_maintenance(cap)

            if excerpt:
                hits += 1
                last_excerpt = excerpt
                if hits >= confirm_checks:
                    self._record_maintenance(last_excerpt, stage="web")
                    return last_excerpt
                if idx + 1 < confirm_checks:
                    time.sleep(confirm_interval)
            else:
                break
        return None

    def check_ingame_ocr_maintenance(self, ocr_boxes: list[Any], _task: Any = None) -> str | None:
        """Hook target for BaseWWTask.wait_login to detect in-game server maintenance popups."""
        mcfg = self._maintenance_cfg()
        if not mcfg.get("enabled", True):
            return None
        keywords = list(mcfg.get("keywords") or DEFAULT_MAINTENANCE_KEYWORDS)
        confirm_checks = max(1, int(mcfg.get("confirm_checks", 2)))

        joined = "\n".join(str(getattr(b, "name", b)) for b in (ocr_boxes or []) if b is not None)
        excerpt = match_maintenance_text(joined, keywords)
        if not excerpt:
            self._ocr_maintenance_hits = 0
            return None

        self._ocr_maintenance_hits += 1
        logger.warning(
            "In-game maintenance text matched (%d/%d): %s",
            self._ocr_maintenance_hits,
            confirm_checks,
            excerpt,
        )
        if self._ocr_maintenance_hits >= confirm_checks:
            self._ocr_maintenance_hits = 0
            self._record_maintenance(excerpt, stage="ingame_ocr")
            return excerpt
        return None

    def _llm_verify_maintenance(self, cap: HeadlessBrowserCaptureMethod) -> str | None:
        if self._llm_vision_getter is None:
            return None
        vision = self._llm_vision_getter()
        if vision is None or not vision.enabled:
            return None
        shot = cap.capture_jpeg(quality=80, width=1280)
        if not shot:
            return None
        try:
            ans = vision.analyze_screen(
                shot,
                '判断这张截图是否显示云游戏或游戏服务器当前正在停服维护而无法进入游戏。'
                '只返回 JSON：{"is_maintenance": true/false, "reason": "简短说明或预计维护时间"}',
            )
            if ans.get("is_maintenance") is True:
                return str(ans.get("reason") or "多模态模型判定当前服务器维护中")[:240]
        except Exception as e:
            logger.debug("LLM maintenance verification failed: %s", e)
        return None

    def _record_maintenance(self, detail: str, *, stage: str) -> str:
        screenshot_path = ""
        mcfg = self._maintenance_cfg()
        if mcfg.get("save_screenshot", True):
            cap = self._capture()
            if cap is not None and cap.connected():
                png = cap.capture_png()
                if png:
                    self.logs_dir.mkdir(parents=True, exist_ok=True)
                    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                    out = self.logs_dir / f"maintenance_{ts}.png"
                    try:
                        out.write_bytes(png)
                        screenshot_path = str(out)
                    except OSError as e:
                        logger.warning("Failed to save maintenance screenshot: %s", e)
        with self._lock:
            self.state = "maintenance"
            self.maintenance_info = {
                "stage": stage,
                "detail": detail,
                "detected_at": datetime.now().isoformat(timespec="seconds"),
                "screenshot_path": screenshot_path,
            }
        return screenshot_path

    # ── Phone + SMS login helpers ──

    @staticmethod
    def _login_result(ok: bool, logged_in: bool, stage: str, message: str, **extra: Any) -> dict[str, Any]:
        result: dict[str, Any] = {
            "ok": bool(ok),
            "logged_in": bool(logged_in),
            "stage": stage,
            "message": message,
        }
        result.update(extra)
        return result

    @staticmethod
    def _captcha_info(state: dict[str, Any]) -> dict[str, Any]:
        raw = state.get("captcha")
        if not isinstance(raw, dict):
            raw = {}
        hint = raw.get("hint") or ""
        return {
            "active": bool(raw.get("active")),
            "box": raw.get("box"),
            "hint": str(hint)[:100],
        }

    @staticmethod
    def _mask_phone(phone: str) -> str:
        if len(phone) >= 7:
            return phone[:3] + "****" + phone[-4:]
        if len(phone) >= 3:
            return phone[:1] + "****" + phone[-1:]
        return "****"

    def _login_stopped(self, stage: str, message: str) -> dict[str, Any]:
        return self._login_result(
            False,
            False,
            stage,
            message,
            state="stopped",
            captcha_required=False,
            captcha={"active": False, "box": None, "hint": ""},
            sms_countdown=0,
            error_message="",
            login_dialog_visible=False,
        )

    def login_status(self) -> dict[str, Any]:
        """Return the current cross-frame login state without changing the page."""
        cap = self._capture()
        if cap is None or not cap.connected():
            with self._lock:
                self.logged_in = False
            return {
                "ok": True,
                "connected": False,
                "logged_in": False,
                "stage": "browser_not_running",
                "state": "stopped",
                "captcha_required": False,
                "captcha": {"active": False, "box": None, "hint": ""},
                "sms_countdown": 0,
                "error_message": "",
                "login_dialog_visible": False,
                "message": "无头浏览器未启动",
            }

        st = self.inspect_login_state()
        if st["logged_in"]:
            stage = "logged_in"
            message = "当前已处于登录状态"
        elif st["captcha_required"]:
            stage = "captcha_required"
            message = "检测到人机验证，请人工完成验证后继续"
        elif st["login_dialog_visible"]:
            stage = "login_dialog_open"
            message = "登录窗口已打开，请输入手机号"
        else:
            stage = "need_login"
            message = "当前未登录，请拉起登录窗口"

        result = dict(st)
        result.update(
            self._login_result(
                True,
                bool(st["logged_in"]),
                stage,
                message,
                state=st["state"],
                captcha_required=bool(st["captcha_required"]),
                captcha=self._captcha_info(st),
                sms_countdown=int(st["sms_countdown"]),
                error_message=st["error_message"],
                login_dialog_visible=bool(st["login_dialog_visible"]),
            )
        )
        return result

    def login_open(
        self,
        *,
        force: bool = False,
        timeout: float = 8.0,
        poll_interval: float = 0.4,
    ) -> dict[str, Any]:
        """Open the Kuro H5 SDK phone/SMS login dialog by clicking a visible login/start entry."""
        cap = self._capture()
        if cap is None or not cap.connected():
            return self._login_stopped("browser_not_running", "无头浏览器未启动")

        maint = self.check_web_maintenance(confirm=False)
        if maint:
            raise ServerMaintenanceError("检测到云游戏服务器正在维护", detail=maint)

        def _h5_phone_ready(state: dict[str, Any]) -> bool:
            if state.get("h5_sdk_phone_visible"):
                return True
            check_fn = getattr(cap, "has_visible_selector_in_frames", None)
            if callable(check_fn):
                try:
                    probe = check_fn(["#anchor-phone"], prefer_url_substr=H5_SDK_FRAME_URL_HINT)
                    if isinstance(probe, dict) and probe.get("found"):
                        return True
                except Exception:
                    pass
            return False

        st = self.inspect_login_state()
        if not force and st["logged_in"]:
            return self._login_result(
                True,
                True,
                "already_logged_in",
                "当前已处于登录状态",
                state=st["state"],
                has_sdk_token=bool(st.get("has_sdk_token")),
                cuid=str(st.get("cuid") or ""),
            )
        if not force and (st["login_dialog_visible"] or _h5_phone_ready(st)):
            return self._login_result(
                True,
                False,
                "login_dialog_open",
                "登录窗口已打开，请输入手机号",
                state=st["state"],
                captcha_required=bool(st["captcha_required"]),
                captcha=self._captcha_info(st),
                sms_countdown=int(st["sms_countdown"]),
                error_message=st["error_message"],
                login_dialog_visible=True,
                h5_sdk_frame_present=bool(st.get("h5_sdk_frame_present")),
                h5_sdk_phone_visible=bool(st.get("h5_sdk_phone_visible") or _h5_phone_ready(st)),
                has_sdk_token=bool(st.get("has_sdk_token")),
                cuid=str(st.get("cuid") or ""),
            )

        self._click_text_frames(cap, ["开始游戏", "登录", "手机号登录", "立即登录", "登录/注册", "进入游戏"])

        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            st = self.inspect_login_state()
            phone_ready = _h5_phone_ready(st)
            if phone_ready or st["login_dialog_visible"]:
                return self._login_result(
                    True,
                    False,
                    "login_dialog_open",
                    "已拉起登录窗口，请输入手机号",
                    state=st["state"],
                    captcha_required=bool(st["captcha_required"]),
                    captcha=self._captcha_info(st),
                    sms_countdown=int(st["sms_countdown"]),
                    error_message=st["error_message"],
                    login_dialog_visible=True,
                    h5_sdk_frame_present=bool(st.get("h5_sdk_frame_present")),
                    h5_sdk_phone_visible=bool(phone_ready),
                    has_sdk_token=bool(st.get("has_sdk_token")),
                    cuid=str(st.get("cuid") or ""),
                )
            if not force and st["logged_in"]:
                return self._login_result(
                    True,
                    True,
                    "already_logged_in",
                    "检测到已登录",
                    state=st["state"],
                    has_sdk_token=bool(st.get("has_sdk_token")),
                    cuid=str(st.get("cuid") or ""),
                )
            if time.monotonic() >= deadline:
                break
            time.sleep(max(0.05, float(poll_interval)))

        return self._login_result(
            False,
            False,
            "login_dialog_not_found",
            "未检测到登录弹窗，请查看左侧实时画面手动点击登录",
            state=st["state"],
            h5_sdk_frame_present=bool(st.get("h5_sdk_frame_present")),
            h5_sdk_phone_visible=False,
            has_sdk_token=bool(st.get("has_sdk_token")),
            cuid=str(st.get("cuid") or ""),
        )

    def login_input_phone(self, phone: str, *, agree: bool = True) -> dict[str, Any]:
        """Fill the phone input (preferring native Playwright fill on Kuro H5 SDK ``#anchor-phone``)."""
        cap = self._capture()
        if cap is None or not cap.connected():
            return self._login_stopped("browser_not_running", "无头浏览器未启动")

        maint = self.check_web_maintenance(confirm=False)
        if maint:
            raise ServerMaintenanceError("检测到云游戏服务器正在维护", detail=maint)

        phone_clean = re.sub(r"\s+", "", (phone or ""))
        if not re.fullmatch(r"\d{6,15}", phone_clean):
            return self._login_result(False, False, "invalid_phone", "手机号格式不正确", state=self.state)

        filled = False
        used_selector = ""
        fill_fn = getattr(cap, "find_frame_and_fill", None)
        if callable(fill_fn):
            try:
                native_res = fill_fn(["#anchor-phone"], phone_clean, prefer_url_substr=H5_SDK_FRAME_URL_HINT)
            except Exception as e:
                logger.debug("Native #anchor-phone fill failed: %s", e)
                native_res = None
            if isinstance(native_res, dict) and native_res.get("ok"):
                filled = True
                used_selector = str(native_res.get("selector") or "#anchor-phone")
                if agree:
                    click_fn = getattr(cap, "find_frame_and_click", None)
                    if callable(click_fn):
                        try:
                            click_fn(
                                ["#anchor-agreement"],
                                prefer_url_substr=H5_SDK_FRAME_URL_HINT,
                                only_if_unchecked=True,
                            )
                        except Exception as e:
                            logger.debug("Native #anchor-agreement click failed: %s", e)

        if not filled:
            frames, _ = self._eval_frames(cap, _FILL_PHONE_JS, {"phone": phone_clean, "agree": bool(agree)})
            filled = any(
                isinstance(frame.get("result"), dict) and frame["result"].get("ok")
                for frame in frames
            )

        if not filled:
            return self._login_result(
                False,
                False,
                "phone_input_not_found",
                "未找到手机号输入框，请先拉起登录窗口",
                state=self.state,
            )

        return self._login_result(
            True,
            False,
            "phone_filled",
            "已填入手机号",
            state=self.state,
            phone_masked=self._mask_phone(phone_clean),
            agreed=bool(agree),
            selector=used_selector,
        )

    def login_send_code(self, *, timeout: float = 5.0, poll_interval: float = 0.4) -> dict[str, Any]:
        """Click the SMS send button (preferring ``#anchor-get-code``) and poll for CAPTCHA/countdown/error."""
        cap = self._capture()
        if cap is None or not cap.connected():
            return self._login_stopped("browser_not_running", "无头浏览器未启动")

        maint = self.check_web_maintenance(confirm=False)
        if maint:
            raise ServerMaintenanceError("检测到云游戏服务器正在维护", detail=maint)

        clicked = False
        click_fn = getattr(cap, "find_frame_and_click", None)
        if callable(click_fn):
            try:
                native_res = click_fn(["#anchor-get-code"], prefer_url_substr=H5_SDK_FRAME_URL_HINT)
            except Exception as e:
                logger.debug("Native #anchor-get-code click failed: %s", e)
                native_res = None
            if isinstance(native_res, dict) and native_res.get("clicked"):
                clicked = True

        if not clicked:
            frames, _ = self._eval_frames(cap, _CLICK_SEND_CODE_JS)
            clicked = any(
                isinstance(frame.get("result"), dict) and frame["result"].get("clicked")
                for frame in frames
            )
        if not clicked:
            return self._login_result(
                False,
                False,
                "send_button_not_found",
                "未找到获取验证码按钮，请查看实时画面手动点击",
                state=self.state,
                captcha_required=False,
            )

        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            st = self.inspect_login_state()
            if st["captcha_required"]:
                return self._login_result(
                    True,
                    False,
                    "captcha_required",
                    "已触发人机验证，请获取验证码图片并在人工完成拖拽/点选后继续",
                    state=st["state"],
                    captcha_required=True,
                    captcha=self._captcha_info(st),
                    sms_countdown=int(st["sms_countdown"]),
                    error_message=st["error_message"],
                )
            if int(st["sms_countdown"]) > 0 or st.get("sms_sent_toast"):
                return self._login_result(
                    True,
                    False,
                    "code_sent",
                    "短信验证码已发送，请查收并输入验证码",
                    state=st["state"],
                    captcha_required=False,
                    sms_countdown=int(st["sms_countdown"]),
                )
            if st["error_message"]:
                return self._login_result(
                    False,
                    False,
                    "send_failed",
                    f"获取验证码失败：{st['error_message']}",
                    state=st["state"],
                    captcha_required=False,
                    error_message=st["error_message"],
                )
            if time.monotonic() >= deadline:
                break
            time.sleep(max(0.05, float(poll_interval)))

        return self._login_result(
            False,
            False,
            "send_unconfirmed",
            "已点击获取验证码，但未检测到倒计时或人机验证弹窗，请查看实时画面确认",
            state=st["state"],
            captcha_required=False,
        )

    def login_get_captcha(self) -> dict[str, Any]:
        """Report whether a human verification challenge is currently visible."""
        cap = self._capture()
        if cap is None or not cap.connected():
            return self._login_result(
                True,
                False,
                "browser_not_running",
                "无头浏览器未启动",
                connected=False,
                state="stopped",
                captcha_required=False,
                captcha={"active": False, "box": None, "hint": ""},
                sms_countdown=0,
                error_message="",
                login_dialog_visible=False,
            )
        st = self.inspect_login_state()
        cap_info = self._captcha_info(st)
        active = bool(cap_info["active"])
        return self._login_result(
            True,
            bool(st["logged_in"]),
            "captcha_required" if active else "no_captcha",
            "检测到人机验证，请人工完成验证" if active else "当前未触发人机验证",
            connected=True,
            state=st["state"],
            captcha_required=active,
            captcha=cap_info,
            sms_countdown=int(st["sms_countdown"]),
            error_message=st["error_message"],
            login_dialog_visible=bool(st["login_dialog_visible"]),
        )

    def login_get_captcha_image(self) -> bytes | None:
        """Return a cropped CAPTCHA screenshot for a human, or the full viewport."""
        st = self.inspect_login_state()
        cap_info = self._captcha_info(st)
        if not cap_info["active"]:
            return None
        cap = self._capture()
        if cap is None or not cap.connected():
            return None

        box = cap_info.get("box")
        if isinstance(box, dict):
            try:
                x = float(box.get("x", 0.0))
                y = float(box.get("y", 0.0))
                width = float(box.get("width", 0.0))
                height = float(box.get("height", 0.0))
            except (TypeError, ValueError):
                width = height = 0.0
            clip_fn = getattr(cap, "capture_clip_png", None)
            if callable(clip_fn) and width > 0 and height > 0:
                try:
                    png = clip_fn(x, y, width, height)
                except Exception as e:  # pragma: no cover - backend specific
                    logger.debug("capture_clip_png failed: %s", e)
                    png = None
                if png:
                    return png

        fallback_fn = getattr(cap, "capture_png", None)
        if callable(fallback_fn):
            try:
                return fallback_fn()
            except Exception as e:  # pragma: no cover - backend specific
                logger.debug("capture_png failed: %s", e)
                return None
        return None

    def login_interact_captcha(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        wait_after: float = 1.5,
    ) -> dict[str, Any]:
        """Forward a human CAPTCHA drag/click/refresh action, then re-check state.

        This method deliberately never solves, guesses, or automates a challenge.
        """
        cap = self._capture()
        if cap is None or not cap.connected():
            return self._login_stopped("browser_not_running", "无头浏览器未启动")

        action_clean = str(action or "").strip().lower()
        values = params if isinstance(params, dict) else {}
        st = self.inspect_login_state()
        cap_info = self._captcha_info(st)
        relative = bool(values.get("relative_to_box"))
        box = cap_info.get("box") if isinstance(cap_info.get("box"), dict) else None
        base_x = 0.0
        base_y = 0.0
        if relative and box:
            try:
                base_x = float(box.get("x", 0.0))
                base_y = float(box.get("y", 0.0))
            except (TypeError, ValueError):
                base_x = 0.0
                base_y = 0.0

        def _number(key: str, default: float | None = None) -> float:
            raw = values.get(key, default)
            if raw is None:
                raise ValueError(key)
            return float(raw)

        try:
            if action_clean == "drag":
                x1 = _number("x1") + base_x
                y1 = _number("y1") + base_y
                x2 = _number("x2") + base_x
                y2 = _number("y2") + base_y
                duration_ms = int(float(values.get("duration_ms", 350) or 350))
                steps = int(float(values.get("steps", 16) or 16))
                drag_fn = getattr(cap, "remote_drag", None)
                if not callable(drag_fn):
                    return self._login_result(
                        False, bool(st["logged_in"]), "action_unavailable", "当前浏览器不支持拖拽操作"
                    )
                try:
                    acted = drag_fn(x1, y1, x2, y2, duration_ms=duration_ms, steps=steps)
                except TypeError:
                    acted = drag_fn(x1, y1, x2, y2)
                if acted is False:
                    return self._login_result(
                        False, bool(st["logged_in"]), "action_failed", "拖拽操作未执行成功"
                    )
            elif action_clean == "clicks":
                points = values.get("points")
                if not isinstance(points, (list, tuple)) or not points:
                    return self._login_result(
                        False, bool(st["logged_in"]), "invalid_params", "clicks 操作需要非空 points 列表"
                    )
                click_fn = getattr(cap, "remote_click", None)
                if not callable(click_fn):
                    return self._login_result(
                        False, bool(st["logged_in"]), "action_unavailable", "当前浏览器不支持点击操作"
                    )
                parsed: list[tuple[float, float]] = []
                for point in points:
                    if isinstance(point, dict):
                        px = float(point.get("x"))
                        py = float(point.get("y"))
                    elif isinstance(point, (list, tuple)) and len(point) >= 2:
                        px = float(point[0])
                        py = float(point[1])
                    else:
                        raise ValueError("point")
                    parsed.append((px + base_x, py + base_y))
                for index, (px, py) in enumerate(parsed):
                    acted = click_fn(px, py)
                    if acted is False:
                        return self._login_result(
                            False, bool(st["logged_in"]), "action_failed", "点击操作未执行成功"
                        )
                    if index < len(parsed) - 1:
                        time.sleep(0.15)
            elif action_clean == "refresh":
                frames, _ = self._eval_frames(cap, _CLICK_CAPTCHA_REFRESH_JS)
                refreshed = any(
                    isinstance(frame.get("result"), dict) and frame["result"].get("clicked")
                    for frame in frames
                )
                if not refreshed:
                    return self._login_result(
                        False,
                        bool(st["logged_in"]),
                        "refresh_button_not_found",
                        "未找到人机验证刷新按钮，请查看实时画面手动刷新",
                        captcha_required=bool(st["captcha_required"]),
                        captcha=cap_info,
                    )
            else:
                return self._login_result(
                    False,
                    bool(st["logged_in"]),
                    "invalid_action",
                    "不支持的人机验证操作，仅支持 drag/clicks/refresh",
                )
        except (TypeError, ValueError):
            return self._login_result(
                False,
                bool(st["logged_in"]),
                "invalid_params",
                "人机验证操作参数无效",
                captcha_required=bool(st["captcha_required"]),
                captcha=cap_info,
            )

        time.sleep(max(0.0, float(wait_after)))
        st = self.inspect_login_state()
        cap_info = self._captcha_info(st)

        if action_clean == "refresh":
            return self._login_result(
                True,
                bool(st["logged_in"]),
                "captcha_refreshed",
                "已刷新人机验证，请重新查看验证图或实时画面",
                state=st["state"],
                captcha_required=bool(cap_info["active"]),
                captcha=cap_info,
                sms_countdown=int(st["sms_countdown"]),
                error_message=st["error_message"],
            )

        if cap_info["active"]:
            return self._login_result(
                False,
                bool(st["logged_in"]),
                "captcha_still_required",
                "人机验证仍在进行中，请人工完成验证后继续",
                state=st["state"],
                captcha_required=True,
                captcha=cap_info,
                sms_countdown=int(st["sms_countdown"]),
                error_message=st["error_message"],
            )
        if int(st["sms_countdown"]) > 0 or st.get("sms_sent_toast"):
            return self._login_result(
                True,
                bool(st["logged_in"]),
                "captcha_passed_code_sent",
                "人机验证已通过，短信验证码已发送",
                state=st["state"],
                captcha_required=False,
                captcha=cap_info,
                sms_countdown=int(st["sms_countdown"]),
                error_message=st["error_message"],
            )
        if st["error_message"]:
            return self._login_result(
                False,
                bool(st["logged_in"]),
                "captcha_error",
                f"人机验证后出现错误：{st['error_message']}",
                state=st["state"],
                captcha_required=False,
                captcha=cap_info,
                error_message=st["error_message"],
            )
        return self._login_result(
            True,
            bool(st["logged_in"]),
            "captcha_passed",
            "人机验证已通过，请继续获取或输入短信验证码",
            state=st["state"],
            captcha_required=False,
            captcha=cap_info,
            error_message=st["error_message"],
        )

    def login_input_code(self, code: str) -> dict[str, Any]:
        """Fill the visible SMS verification-code input (preferring native fill on ``#anchor-code``)."""
        cap = self._capture()
        if cap is None or not cap.connected():
            return self._login_stopped("browser_not_running", "无头浏览器未启动")

        code_clean = re.sub(r"\s+", "", (code or ""))
        if not re.fullmatch(r"\d{4,8}", code_clean):
            return self._login_result(False, False, "invalid_code", "验证码格式不正确（需4~8位数字）", state=self.state)

        filled = False
        used_selector = ""
        fill_fn = getattr(cap, "find_frame_and_fill", None)
        if callable(fill_fn):
            try:
                native_res = fill_fn(
                    ["#anchor-code", ".__sdk__verification-code"],
                    code_clean,
                    prefer_url_substr=H5_SDK_FRAME_URL_HINT,
                )
            except Exception as e:
                logger.debug("Native #anchor-code fill failed: %s", e)
                native_res = None
            if isinstance(native_res, dict) and native_res.get("ok"):
                filled = True
                used_selector = str(native_res.get("selector") or "#anchor-code")

        if not filled:
            frames, _ = self._eval_frames(cap, _FILL_CODE_JS, code_clean)
            filled = any(
                isinstance(frame.get("result"), dict) and frame["result"].get("ok")
                for frame in frames
            )
        if not filled:
            return self._login_result(
                False,
                False,
                "code_input_not_found",
                "未找到验证码输入框，请查看实时画面手动输入",
                state=self.state,
            )
        return self._login_result(True, False, "code_filled", "已填入验证码", state=self.state, selector=used_selector)

    def login_submit(
        self,
        account_tag: str = "default",
        *,
        timeout: float = 15.0,
        poll_interval: float = 0.5,
    ) -> dict[str, Any]:
        """Ensure agreement is ticked, click ``#anchor-login``, and strictly wait for ``has_sdk_token`` + dialog close."""
        cap = self._capture()
        if cap is None or not cap.connected():
            return self._login_stopped("browser_not_running", "无头浏览器未启动")

        maint = self.check_web_maintenance(confirm=False)
        if maint:
            raise ServerMaintenanceError("检测到云游戏服务器正在维护", detail=maint)

        clicked = False
        click_fn = getattr(cap, "find_frame_and_click", None)
        if callable(click_fn):
            try:
                click_fn(
                    ["#anchor-agreement"],
                    prefer_url_substr=H5_SDK_FRAME_URL_HINT,
                    only_if_unchecked=True,
                )
            except Exception as e:
                logger.debug("Native #anchor-agreement check failed: %s", e)
            try:
                native_res = click_fn(["#anchor-login"], prefer_url_substr=H5_SDK_FRAME_URL_HINT)
            except Exception as e:
                logger.debug("Native #anchor-login click failed: %s", e)
                native_res = None
            if isinstance(native_res, dict) and native_res.get("clicked"):
                clicked = True

        if not clicked:
            frames, _ = self._eval_frames(cap, _CLICK_LOGIN_SUBMIT_JS, {"agree": True})
            clicked = any(
                isinstance(frame.get("result"), dict)
                and (frame["result"].get("clicked") or frame["result"].get("ok"))
                for frame in frames
            )
        if not clicked:
            return self._login_result(
                False,
                False,
                "login_button_not_found",
                "未找到登录按钮，请查看实时画面手动提交登录",
                state=self.state,
            )

        deadline = time.monotonic() + max(0.0, float(timeout))
        st = self.inspect_login_state()
        while True:
            maint = self.check_web_maintenance(confirm=False)
            if maint:
                raise ServerMaintenanceError("检测到云游戏服务器正在维护", detail=maint)

            st = self.inspect_login_state()
            if st["captcha_required"]:
                return self._login_result(
                    False,
                    False,
                    "captcha_required",
                    "提交登录时触发人机验证，请手动完成验证后重试",
                    state=st["state"],
                    captcha_required=True,
                    captcha=self._captcha_info(st),
                    error_message=st["error_message"],
                    has_sdk_token=bool(st.get("has_sdk_token")),
                    cuid=str(st.get("cuid") or ""),
                )
            if st["error_message"]:
                return self._login_result(
                    False,
                    False,
                    "login_failed",
                    f"登录失败：{st['error_message']}",
                    state=st["state"],
                    error_message=st["error_message"],
                    has_sdk_token=bool(st.get("has_sdk_token")),
                    cuid=str(st.get("cuid") or ""),
                )
            if st["logged_in"]:
                self.save_session_backup(account_tag)
                with self._lock:
                    self.logged_in = True
                    if self.state not in ("maintenance", "disconnected"):
                        self.state = st["state"]
                return self._login_result(
                    True,
                    True,
                    "logged_in",
                    "登录成功，登录态已持久化保存",
                    state=self.state,
                    has_sdk_token=bool(st.get("has_sdk_token")),
                    cuid=str(st.get("cuid") or ""),
                )
            if time.monotonic() >= deadline:
                break
            time.sleep(max(0.05, float(poll_interval)))

        return self._login_result(
            False,
            False,
            "login_timeout",
            "提交登录后未确认登录成功（超时），请检查验证码或查看实时画面",
            state=self.state,
            captcha_required=bool(st.get("captcha_required")),
            captcha=self._captcha_info(st),
            sms_countdown=int(st.get("sms_countdown", 0)),
            error_message=st.get("error_message", ""),
            login_dialog_visible=bool(st.get("login_dialog_visible")),
            has_sdk_token=bool(st.get("has_sdk_token")),
            cuid=str(st.get("cuid") or ""),
        )

    def inject_session(
        self,
        sdk_login_info: dict[str, Any],
        *,
        kr_sdk_storage: dict[str, Any] | str | None = None,
        account_tag: str = "default",
        reload: bool = True,
        verify_timeout: float = 8.0,
        poll_interval: float = 0.5,
    ) -> dict[str, Any]:
        """Inject external Kuro H5 SDK login info into browser localStorage and strictly verify login."""
        cap = self._capture()
        if cap is None or not cap.connected():
            return self._login_stopped("browser_not_running", "无头浏览器未启动")

        if not isinstance(sdk_login_info, dict):
            return self._login_result(False, False, "invalid_session", "sdk_login_info 必须为 JSON 对象", state=self.state)

        token = str(sdk_login_info.get("token") or "").strip()
        cuid = str(sdk_login_info.get("cuid") or "").strip()
        if not token or not cuid:
            return self._login_result(
                False,
                False,
                "invalid_session",
                "sdk_login_info 必须包含非空的 token 与 cuid",
                state=self.state,
            )

        inject_fn = getattr(cap, "inject_kuro_session", None)
        if not callable(inject_fn):
            return self._login_result(
                False,
                False,
                "inject_unavailable",
                "当前浏览器后端不支持会话注入",
                state=self.state,
            )

        normalized = dict(sdk_login_info)
        normalized["token"] = token
        normalized["cuid"] = cuid

        inject_res = inject_fn(normalized, kr_sdk_storage=kr_sdk_storage, reload=bool(reload))
        if not isinstance(inject_res, dict) or not inject_res.get("ok"):
            return self._login_result(
                False,
                False,
                "session_inject_failed",
                "写入云游戏浏览器存储失败",
                state=self.state,
            )

        deadline = time.monotonic() + max(0.0, float(verify_timeout))
        st = self.inspect_login_state()
        while True:
            st = self.inspect_login_state()
            if st["logged_in"] and st.get("has_sdk_token"):
                self.save_session_backup(account_tag)
                with self._lock:
                    self.logged_in = True
                    if self.state not in ("maintenance", "disconnected"):
                        self.state = st["state"]
                return self._login_result(
                    True,
                    True,
                    "session_injected",
                    "云游戏登录态注入并校验成功，已持久化保存",
                    state=self.state,
                    has_sdk_token=True,
                    cuid=str(st.get("cuid") or cuid),
                    reloaded=bool(inject_res.get("reloaded")),
                    kr_sdk_written=bool(inject_res.get("kr_sdk_written")),
                )
            if time.monotonic() >= deadline:
                break
            time.sleep(max(0.05, float(poll_interval)))

        return self._login_result(
            False,
            False,
            "session_inject_unverified",
            "已写入登录态但页面校验未通过，请确认 token/cuid 有效或刷新页面查看",
            state=st.get("state", self.state),
            has_sdk_token=bool(st.get("has_sdk_token")),
            cuid=str(st.get("cuid") or ""),
            login_dialog_visible=bool(st.get("login_dialog_visible")),
            reloaded=bool(inject_res.get("reloaded")),
            kr_sdk_written=bool(inject_res.get("kr_sdk_written")),
        )

    def sms_send_code(self, phone: str) -> dict[str, Any]:
        """Backward-compatible wrapper: open login, fill phone, request SMS code."""
        opened = self.login_open()
        if opened.get("ok") and opened.get("logged_in"):
            return opened
        filled = self.login_input_phone(phone)
        if not filled.get("ok"):
            return filled
        return self.login_send_code()

    def sms_verify_code(
        self,
        code: str,
        account_tag: str = "default",
        *,
        timeout: float = 15.0,
        poll_interval: float = 0.5,
    ) -> dict[str, Any]:
        """Backward-compatible wrapper: fill code then submit login."""
        filled = self.login_input_code(code)
        if not filled.get("ok"):
            return filled
        return self.login_submit(account_tag=account_tag, timeout=timeout, poll_interval=poll_interval)

    def save_session_backup(self, account_tag: str = "default") -> str | None:
        """Persist encrypted Playwright storage_state snapshot as an extra backup."""
        cap = self._capture()
        if cap is None:
            return None
        state = cap.export_storage_state()
        if not state:
            return None
        try:
            self.sessions_dir.mkdir(parents=True, exist_ok=True)
            out = self.sessions_dir / f"{sanitize_account_tag(account_tag)}.enc"
            encrypted = encrypt_secret(json.dumps(state, ensure_ascii=False), key_path=self.key_path)
            out.write_text(encrypted, encoding="utf-8")
            logger.info("Saved encrypted cloud session backup: %s", out)
            return str(out)
        except Exception as e:
            logger.warning("Failed to save cloud session backup: %s", e)
            return None

    # ── Popup dismissal & enter game / queue polling ──

    def dismiss_popups(
        self,
        cap: HeadlessBrowserCaptureMethod,
        *,
        popup_blocking: bool = False,
        popup_hint: str = "",
        attempt: int = 0,
    ) -> dict[str, Any]:
        """Dismiss post-login reward/gift overlays (e.g. 赠送畅玩卡 '点击空白处关闭') and notices.

        For fullscreen overlays that instruct '点击空白处关闭', clicks a safe outer corner
        of the viewport via real Playwright mouse input (since clicking the hint text itself
        often does nothing), plus clicks modal masks / safe dismissal buttons.
        """
        acted = False
        method = ""
        hint = popup_hint

        # 1. If a "点击空白处关闭" fullscreen popup is visible, click a real blank backdrop corner
        if popup_blocking:
            vw = float(getattr(cap, "width", 1920) or 1920)
            vh = float(getattr(cap, "height", 1080) or 1080)
            blank_points = (
                (max(20.0, vw * 0.03), max(20.0, vh * 0.05)),
                (min(vw - 20.0, vw * 0.97), max(20.0, vh * 0.05)),
                (max(20.0, vw * 0.03), min(vh - 20.0, vh * 0.95)),
                (min(vw - 20.0, vw * 0.97), min(vh - 20.0, vh * 0.95)),
                (vw * 0.5, min(vh - 20.0, vh * 0.96)),
            )
            px, py = blank_points[attempt % len(blank_points)]
            click_fn = getattr(cap, "remote_click", None)
            if callable(click_fn):
                try:
                    if click_fn(px, py):
                        acted = True
                        method = "blank_corner_click"
                        logger.info(
                            "Dismissed cloud fullscreen popup (%s) via blank-area click (%.0f, %.0f)",
                            hint or "点击空白处关闭",
                            px,
                            py,
                        )
                except Exception as e:
                    logger.debug("Blank-area click failed: %s", e)
            if attempt >= 2:
                key_fn = getattr(cap, "remote_key", None)
                if callable(key_fn):
                    try:
                        key_fn("Escape")
                        acted = True
                        method = method or "escape_key"
                    except Exception:
                        pass

        # 2. Also inspect/dismiss modal masks, safe notice buttons, and modal close icons across frames
        frames, _ = self._eval_frames(cap, _DISMISS_POPUP_JS)
        for frame in frames:
            res = frame.get("result")
            if isinstance(res, dict) and res.get("dismissed"):
                acted = True
                method = method or str(res.get("method") or "dom_dismiss")
                hint = hint or str(res.get("hint") or "")
                logger.info("Dismissed cloud popup via %s (%s)", res.get("method"), res.get("hint"))
                break

        return {"dismissed": acted, "method": method, "hint": hint}

    def handle_queue_preference_modal(self, cap: HeadlessBrowserCaptureMethod) -> dict[str, Any]:
        """Select '排队速度优先' and confirm in Kuro Cloud's '排队模式偏好' dialog."""
        option_clicked = False
        option_text = ""

        # Prefer native Playwright click on text='排队速度优先' if available, falling back to cross-frame JS
        click_fn = getattr(cap, "find_frame_and_click", None)
        if callable(click_fn):
            try:
                native_res = click_fn(["text=排队速度优先"], prefer_url_substr=None, timeout_ms=1000)
                if isinstance(native_res, dict) and native_res.get("clicked"):
                    option_clicked = True
                    option_text = "排队速度优先"
            except Exception as e:
                logger.debug("Native click for 排队速度优先 failed: %s", e)

        if not option_clicked:
            frames, _ = self._eval_frames(cap, _CLICK_QUEUE_PREF_OPTION_JS)
            for frame in frames:
                res = frame.get("result")
                if isinstance(res, dict) and res.get("clicked"):
                    option_clicked = True
                    option_text = str(res.get("text") or "排队速度优先")
                    break

        if option_clicked:
            logger.info("Selected queue preference option: %s", option_text)
            time.sleep(0.3)

        confirm_clicked = False
        confirm_text = ""
        frames, _ = self._eval_frames(cap, _CLICK_QUEUE_PREF_CONFIRM_JS)
        for frame in frames:
            res = frame.get("result")
            if isinstance(res, dict) and res.get("clicked"):
                confirm_clicked = True
                confirm_text = str(res.get("text") or "确认")
                logger.info("Confirmed queue preference modal via button: %s", confirm_text)
                break

        return {
            "handled": option_clicked or confirm_clicked,
            "option_clicked": option_clicked,
            "confirm_clicked": confirm_clicked,
            "confirm_text": confirm_text,
        }

    def handle_cloud_disconnect_modal(
        self,
        cap: HeadlessBrowserCaptureMethod,
        *,
        reason: str = "",
        retry_count: int = 0,
    ) -> dict[str, Any]:
        """Click '退出游戏' on cloud-service connection failure popups to return to lobby and retry."""
        clicked = False
        clicked_text = ""

        click_fn = getattr(cap, "find_frame_and_click", None)
        if callable(click_fn):
            try:
                native_res = click_fn(
                    ["text=退出游戏", "text=重新连接", "text=返回首页"],
                    prefer_url_substr=None,
                    timeout_ms=1000,
                )
                if isinstance(native_res, dict) and native_res.get("clicked"):
                    clicked = True
                    clicked_text = str(native_res.get("selector") or "退出游戏").replace("text=", "")
            except Exception as e:
                logger.debug("Native click for 退出游戏 failed: %s", e)

        if not clicked:
            frames, _ = self._eval_frames(cap, _CLICK_CLOUD_EXIT_JS)
            for frame in frames:
                res = frame.get("result")
                if isinstance(res, dict) and res.get("clicked"):
                    clicked = True
                    clicked_text = str(res.get("text") or "退出游戏")
                    break

        reloaded = False
        if clicked:
            logger.warning(
                "Cloud connection error popup detected (%s); clicked '%s' to exit and retry re-entry (#%d)",
                reason or "云服务连接失败",
                clicked_text,
                retry_count + 1,
            )
        elif retry_count >= 1:
            reload_fn = getattr(cap, "reload_page", None)
            if callable(reload_fn):
                try:
                    reloaded = bool(reload_fn())
                    if reloaded:
                        logger.warning(
                            "Cloud connection error popup (%s) had no clickable exit button; reloaded page (#%d)",
                            reason or "云服务连接失败",
                            retry_count + 1,
                        )
                except Exception as e:
                    logger.debug("Reload after cloud error modal failed: %s", e)

        return {
            "handled": clicked or reloaded,
            "clicked": clicked,
            "text": clicked_text,
            "reloaded": reloaded,
        }

    def enter_game(
        self,
        *,
        timeout: float | None = None,
        stop_event: threading.Event | None = None,
        account_tag: str = "default",
        poll_interval: float = 3.0,
    ) -> dict[str, Any]:
        """Dismiss popups, click 'Start / Enter Game', poll real queue text, and wait for live WebRTC stream."""
        cap = self._capture()
        if cap is None or not cap.connected():
            raise RuntimeError("无头浏览器未启动")

        cloud_cfg = self._settings_getter().get("cloud") or {}
        max_wait = float(timeout if timeout is not None else cloud_cfg.get("queue_timeout", 3600))
        deadline = time.monotonic() + max_wait

        # Check maintenance before proceeding
        maint = self.check_web_maintenance(confirm=True)
        if maint:
            info = self.maintenance_info or {}
            raise ServerMaintenanceError(
                "云游戏服务器维护中",
                detail=maint,
                screenshot_path=info.get("screenshot_path", ""),
            )

        status = self.inspect_state(check_maintenance=False)
        if status["state"] == "need_login":
            raise CloudLoginRequiredError("云·鸣潮尚未登录或登录态已过期，请通过 Web 控制台完成手机号验证码登录")

        if status["state"] == "in_game":
            return {"ok": True, "state": "in_game", "message": "已在云游戏画面中"}

        disconnect_retries = 0
        max_disconnect_retries = 5

        # Handle stale cloud connection failure modal ("云服务连接失败" -> click "退出游戏") if already open
        if status.get("cloud_error_modal") or status["state"] == "disconnected":
            self.handle_cloud_disconnect_modal(
                cap,
                reason=str(status.get("cloud_error_hint") or "云服务连接失败"),
                retry_count=disconnect_retries,
            )
            disconnect_retries += 1
            time.sleep(min(2.0, max(0.05, poll_interval)))
            status = self.inspect_state(check_maintenance=False)
            if status["state"] == "need_login":
                raise CloudLoginRequiredError("云·鸣潮尚未登录或登录态已过期，请通过 Web 控制台完成手机号验证码登录")
            if status["state"] == "in_game":
                return {"ok": True, "state": "in_game", "message": "已在云游戏画面中"}

        # Handle queue preference modal ("排队模式偏好" -> select "排队速度优先") if already open
        if status.get("queue_pref_modal"):
            self.handle_queue_preference_modal(cap)
            time.sleep(min(0.8, max(0.05, poll_interval / 4.0)))
            status = self.inspect_state(check_maintenance=False)
            if status["state"] == "in_game":
                return {"ok": True, "state": "in_game", "message": "已在云游戏画面中"}

        # Dismiss post-login fullscreen gift/畅玩卡/notice popups (up to 3 stacked overlays) before clicking Start Game
        popup_attempts = 0
        for idx in range(3):
            if status.get("queue_pref_modal"):
                self.handle_queue_preference_modal(cap)
                time.sleep(min(0.8, max(0.05, poll_interval / 4.0)))
                status = self.inspect_state(check_maintenance=False)
                break
            if status.get("popup_blocking") or idx == 0:
                d_res = self.dismiss_popups(
                    cap,
                    popup_blocking=bool(status.get("popup_blocking")),
                    popup_hint=str(status.get("popup_hint") or ""),
                    attempt=idx,
                )
                if d_res.get("dismissed"):
                    popup_attempts += 1
                    time.sleep(min(0.8, max(0.05, poll_interval / 4.0)))
                    status = self.inspect_state(check_maintenance=False)
                    if status["state"] == "in_game":
                        return {"ok": True, "state": "in_game", "message": "已在云游戏画面中"}
                    if not status.get("popup_blocking"):
                        break
                else:
                    break

        last_start_click = 0.0
        if status["state"] == "logged_in_lobby" and not status.get("popup_blocking") and not status.get("queue_pref_modal"):
            clicked = self._click_text_frames(cap, ["进入游戏", "开始游戏", "立即畅玩", "启动游戏"])
            if clicked and clicked.get("clicked"):
                last_start_click = time.monotonic()
                logger.info("Clicked cloud lobby button: %s", clicked.get("text"))
                self.save_session_backup(account_tag)

        last_queue_log = ""
        last_lobby_log = 0.0
        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                return {"ok": False, "state": self.state, "message": "已取消进入游戏"}

            maint = self.check_web_maintenance(confirm=True)
            if maint:
                info = self.maintenance_info or {}
                raise ServerMaintenanceError(
                    "云游戏排队/进入期间检测到服务器维护",
                    detail=maint,
                    screenshot_path=info.get("screenshot_path", ""),
                )

            st = self.inspect_state(check_maintenance=False)
            if st["state"] == "need_login":
                raise CloudLoginRequiredError("云·鸣潮要求重新登录（手机号验证码）")
            if st["state"] == "in_game":
                # Dismiss any post-stream web notice/agreement overlay (similar to SRA confirm())
                if st.get("popup_blocking"):
                    self.dismiss_popups(cap, popup_blocking=True, popup_hint=str(st.get("popup_hint") or ""), attempt=0)
                focus_fn = getattr(cap, "focus_game_surface", None)
                if callable(focus_fn):
                    try:
                        focus_fn()
                    except Exception as e:
                        logger.debug("focus_game_surface on in_game handoff failed: %s", e)
                logger.info("Cloud game WebRTC stream is live; handing off to OK-WW tasks.")
                return {"ok": True, "state": "in_game", "message": "已成功进入云游戏"}

            # Handle cloud-service connection failure popup ("云服务连接失败" -> click "退出游戏" and retry)
            if st.get("cloud_error_modal") or st["state"] == "disconnected":
                if disconnect_retries >= max_disconnect_retries:
                    return {
                        "ok": False,
                        "state": "disconnected",
                        "message": f"云服务连续连接失败（{st.get('cloud_error_hint') or '已重试上限'}），请稍后重试",
                    }
                self.handle_cloud_disconnect_modal(
                    cap,
                    reason=str(st.get("cloud_error_hint") or "云服务连接失败"),
                    retry_count=disconnect_retries,
                )
                disconnect_retries += 1
                last_start_click = 0.0  # allow immediate re-entry click once back in lobby
                time.sleep(min(2.0, max(0.05, float(poll_interval))))
                continue

            # Handle "排队模式偏好" modal immediately by selecting "排队速度优先" + confirm
            if st.get("queue_pref_modal"):
                self.handle_queue_preference_modal(cap)
                time.sleep(min(1.0, max(0.05, float(poll_interval))))
                continue

            # Handle any blocking fullscreen popup (e.g. 赠送畅玩卡 '点击空白处关闭') immediately
            if st.get("popup_blocking"):
                self.dismiss_popups(
                    cap,
                    popup_blocking=True,
                    popup_hint=str(st.get("popup_hint") or ""),
                    attempt=popup_attempts,
                )
                popup_attempts += 1
                time.sleep(min(1.0, max(0.05, float(poll_interval))))
                continue

            if st["state"] == "in_queue":
                qinfo = str(st.get("queue_info") or "").strip()
                if qinfo and qinfo != last_queue_log:
                    last_queue_log = qinfo
                    logger.info("Cloud queue status: %s", last_queue_log)
            elif st["state"] == "logged_in_lobby":
                # Clear any non-blocking notice/guide modal, and handle optional queue-tier selection
                self.dismiss_popups(cap, popup_blocking=False, attempt=0)
                self._click_text_frames(cap, ["普通队列", "继续排队"])
                now = time.monotonic()
                if now - last_start_click >= 8.0:
                    clicked = self._click_text_frames(cap, ["进入游戏", "开始游戏", "立即畅玩", "启动游戏"])
                    if clicked and clicked.get("clicked"):
                        last_start_click = now
                        logger.info("Clicked cloud lobby button: %s", clicked.get("text"))
                if now - last_lobby_log >= 15.0:
                    last_lobby_log = now
                    logger.info("Waiting for cloud game stream to start (state=logged_in_lobby)...")

            time.sleep(max(0.05, float(poll_interval)))

        return {"ok": False, "state": self.state, "message": "等待进入云游戏超时"}
