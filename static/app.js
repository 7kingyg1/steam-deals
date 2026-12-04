document.addEventListener('DOMContentLoaded', function () {
  // 移动端筛选面板折叠
  var toggle = document.querySelector('[data-toggle="filters"]');
  var panel = document.querySelector('.filters');
  if (toggle && panel) {
    toggle.addEventListener('click', function () {
      panel.classList.toggle('open');
      toggle.textContent = panel.classList.contains('open') ? '收起筛选条件' : '展开筛选条件';
    });
  }

  // 价格上限边界保护
  var price = document.getElementById('max_price');
  if (price) {
    price.addEventListener('change', function () {
      var v = parseInt(price.value, 10);
      if (!isNaN(v)) {
        if (v < 0) price.value = 0;
        if (v > 999) price.value = 999;
      }
    });
  }

  // 切换排序下拉框时自动提交筛选，操作更顺手
  var form = document.getElementById('filter-form');
  var autoSort = document.querySelector('[data-auto-submit]');
  if (form && autoSort) {
    autoSort.addEventListener('change', function () {
      form.submit();
    });
  }

  if (form) {
    form.addEventListener('submit', function () {
      var btn = form.querySelector('button[type="submit"]');
      if (btn) {
        btn.disabled = true;
        btn.textContent = '筛选中…';
      }
    });
  }

  // 一键复制当前筛选 URL（突出 URL 即状态、可分享特性）
  var copyBtn = document.querySelector('[data-copy-url]');
  if (copyBtn) {
    copyBtn.addEventListener('click', function () {
      var label = copyBtn.querySelector('span');
      var url = window.location.href;
      var done = function () {
        if (label) label.textContent = '已复制链接 ✓';
        copyBtn.classList.add('copied');
        setTimeout(function () {
          if (label) label.textContent = '复制筛选链接';
          copyBtn.classList.remove('copied');
        }, 1800);
      };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(url).then(done).catch(function () {});
      } else {
        var inp = document.createElement('input');
        inp.value = url;
        document.body.appendChild(inp);
        inp.select();
        try { document.execCommand('copy'); done(); } catch (e) {}
        document.body.removeChild(inp);
      }
    });
  }
});
