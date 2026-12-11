// Modified from Alarmo (github.com/nielsfaber/alarmo, Apache License 2.0) for House Modes & Alarm Center; see NOTICE.
import { css, html, LitElement, PropertyValues } from 'lit';
import { customElement, property } from 'lit/decorators.js';

@customElement('hm-collapsible-group')
class HmCollabsibleGroup extends LitElement {
  static get styles() {
    return css`
      :host {
        display: block;
      }
    `;
  }

  render() {
    return html`
      <slot></slot>
    `;
  }

  constructor() {
    super();
    this.addEventListener('clickHeader', this.manageSpoilers);
  }

  manageSpoilers(ev: Event) {
    const el = ev.target as HTMLElement;
    if (el.getAttribute('active')) el.removeAttribute('active');
    else el.setAttribute('active', 'true');

    let active = this.querySelectorAll('hm-collapsible-header[active]');

    active.forEach(function (i) {
      if (i !== el) i.removeAttribute('active');
    });
  }
}

@customElement('hm-collapsible-item')
class AcItem extends LitElement {
  static get styles() {
    return css`
      :host {
        display: block;
      }
    `;
  }

  render() {
    return html`
      <slot></slot>
    `;
  }
}

@customElement('hm-collapsible-header')
class HmCollabsibleHeader extends LitElement {
  @property({ type: CustomEvent })
  clickHeader = new CustomEvent('clickHeader', {
    detail: { message: 'clickHeader happened.' },
    bubbles: true,
    composed: true,
  });

  @property({
    type: Boolean,
    attribute: true,
    reflect: true,
  })
  active = false;

  constructor() {
    super();
    this.addEventListener('click', this.handleClick);
  }

  handleClick() {
    this.dispatchEvent(this.clickHeader);
  }

  private _onKey(ev: KeyboardEvent) {
    if (ev.key !== 'Enter' && ev.key !== ' ') return;
    ev.preventDefault(); // Space would scroll the page
    this.handleClick();
  }

  // The panel's own markup: Home Assistant 2026.12 dropped the Material list item that drew this before.
  render() {
    return html`
      <div class="header" role="button" tabindex="0" aria-expanded=${this.active ? 'true' : 'false'} @keydown=${this._onKey}>
        <div class="avatar"><slot name="icon"></slot></div>
        <div class="text">
          <div class="title"><slot name="title"></slot></div>
          <div class="description"><slot name="description"></slot></div>
        </div>
        <ha-icon icon="hass:chevron-down" class="chevron"></ha-icon>
      </div>
    `;
  }

  static get styles() {
    return css`
      :host {
        display: block;
        cursor: pointer;
      }
      /* the sizes and colors of the two-line list item with an avatar that HA used to provide */
      .header {
        position: relative;
        display: flex;
        align-items: center;
        gap: 16px;
        min-height: 72px;
        padding: 0 16px;
        box-sizing: border-box;
        outline: none;
        font-family: var(--mdc-typography-font-family, var(--ha-font-family-body, Roboto, sans-serif));
      }
      .header:focus-visible {
        box-shadow: inset 0 0 0 2px var(--primary-color);
      }
      .header::before {
        position: absolute;
        top: 0;
        right: 0;
        bottom: 0;
        left: 0;
        pointer-events: none;
        content: '';
        transition: opacity 15ms linear;
        will-change: opacity;
        background-color: var(--primary-text-color, black);
        opacity: 0;
      }
      .header:hover::before {
        opacity: 0.04;
      }
      :host([active]) .header::before {
        opacity: 0.1;
      }
      :host([active]) .header:hover::before {
        opacity: 0.12;
      }
      .header:active::before,
      :host([active]) .header:active::before {
        opacity: 0.14;
      }
      .avatar {
        flex: none;
        width: 40px;
        height: 40px;
        border-radius: 50%;
        display: flex;
        align-items: center;
        justify-content: center;
        color: var(--secondary-text-color);
      }
      ::slotted(ha-icon),
      ::slotted(ha-svg-icon) {
        width: 24px;
        height: 24px;
        padding: 6px;
        display: flex;
        align-items: center;
        justify-content: center;
      }
      .text {
        flex: 1;
        min-width: 0;
        padding: 12px 0;
      }
      .title {
        font-size: 15px;
        line-height: 1.5;
        color: var(--primary-text-color);
      }
      .description {
        font-size: 14px;
        line-height: 1.43;
        color: var(--secondary-text-color);
      }
      .chevron {
        flex: none;
        display: block;
        color: var(--secondary-text-color);
        transition: 0.4s;
      }
      :host([active]) .chevron {
        transform: rotate(180deg);
      }
    `;
  }

  attributeChangedCallback(name, oldval, newval) {
    if (this.hasAttribute('active') && this.nextElementSibling) {
      (this.nextElementSibling as HTMLElement).style.maxHeight = this.nextElementSibling.scrollHeight + 'px';
    } else if (this.nextElementSibling) {
      (this.nextElementSibling as HTMLElement).style.maxHeight = '0px';
    }
    super.attributeChangedCallback(name, oldval, newval);
  }
}

@customElement('hm-collapsible-body')
class HmCollabsibleBody extends LitElement {
  static get styles() {
    return css`
      :host {
        display: block;
        background-color: var(--card-background-color);
        max-height: 0px;
        overflow: hidden;
        transition: max-height 0.2s ease-out;
      }
      .wrapper {
      }
    `;
  }

  render() {
    return html`
      <div class="wrapper">
        <slot>Default details</slot>
      </div>
    `;
  }
}
