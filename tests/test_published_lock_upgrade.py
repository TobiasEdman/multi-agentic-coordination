"""Published receipt upgrades with real filesystem and installer transactions.

The old receipt is frozen release data. Runtime identity and wheel hashing are
stubbed in the fixture below; receipt validation, root separation, child revalidation
and installer mutations use their real implementations.
"""
from __future__ import annotations

import base64
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
import zlib

import pytest

from agentic_task import installer
from agentic_task import verified_context as context
from agentic_task import verified_toolchain as toolchain
from tests.test_installed_review_resources import (
    LEGACY_V4_LOCK,
    _activate_verified_environment,
    _git,
    _repository,
    _synthetic_published_lock,
    _verified_environment,
)

# Published 0.7.1 receipt from the authenticated ce102a6 release. Compressed
# JSON keeps the complete historical profile matrix portable without a live
# host path or network dependency. It is decoded as data, never executed.
PREVIOUS_071_B85 = (
    b'c-rk<O>Y}XlD+#^G<0s#nUUXfYhW7K!|bhrJuC)9WM-tvF+~z2Wm_2dzwb**vPg-dNXfI<o-G^hwpdkJQIQcZ-pk6M|M}sUU'
    b'#>P~D%U*uBJ0g;xw!hvFIVR3*M4Bd<uiX0eDY8Hhz}Ng-G92ezL{@lBOF?6XJvP8KYJ~0KKnG?{x}~Ww%J@BuEGswZ6<ZHT`'
    b'uQk%Cp6Ib$fqxH)G1=d_U1uYZS4qnpO3oN%IxIVldo7pyWz1NpeiSh}MmpcP8W<TP`uGsIGQHe!sVCEnjBx6}R0iZ`MWjtt-'
    b'px>shz=3IpMeUR3l^VyY>UmF%U3EG26))fjDbeKdD1tL0|4U9NBY_0#QkwfW1(kDq4S=}jJE;E#VS^NcsY*K1yUJaE_;Cq0g'
    b'H^JOw$md}&N$4|<(SS(ZJShR|!*r=T~71kuFrm*K!G}}n75{0O}kw8XlaW=bj`1pI%s>WfgAExW;RAj#I47tuyEBy4toCbfu'
    b';~W%MrDC>ClFlvF;*@DMH80KuZHy8fOpCBp$T6IyLr}pyKI(oj>^w5L_sD2x*=TiZMvLV_M!dKkf1S=Bue_EmSKjiYSr2C8;'
    b'D7%9$8UfA?T_Dfp~E=^6KzwHRY)%Bplnh(1Q*1b0IPxt&J@EY6ra2m5hcL}wkhTI<CYlrzy9O*-~ZMJ_1YPV#xrH3wa!5b8K'
    b'+ZGskTt8)=?D-+PjuxKp54Sw8_r<93xk~KPaAeeLGn#XN&D-y#2NdKB?j<Am(98GB#W7Q!7@L;-nQ9j6`E%&{9bmU20L@hL#'
    b'W_F4u;T-Wz|rTutWkMdlBKdkZVI^;I{dOR$s`2CF)Y!DLl7*0L&Gk!8A&wLX**;3eftKZUOD$NqjKQFTLN=xj)gttOSII95Z'
    b'jFj|jX^|dq;YHT`tO+~rpRL#}5ph%Po_mTSHe)I>xne;%Jl;zE$KY>>2;NW&GvKOAUT5C16;w?8vF*iJpX{4I=Evn`ayLcpz'
    b'9FYWs$hG#IQmTm6)#N*<TjO4{YniOp%YO6CBj){;*I#Fg5wEYk9hKGXcDh`QjJEr!!#CUME|7V9muh>_S=N|d9OL<9D)W`Ba'
    b'd>evpFeZ!Y_Zw$eE!^od#GBj>umA-2L1N6&id!LMV)Q7>sh|(Kki2O{_FmkyXd<MJ{<h-y+eJN`(!Lj{BLnH+umONdi;znZ$'
    b'4k`9s2v>O}=f{yc_@TKR(_w<7x>fFo5%t$2hd3v^IP8X&+&|oi#4oBgdY=Pak1KV-3_PE6nEof3LYLH{T{&Pt;^L;|DObH`Z'
    b'hPd5^S7fW=5iP{{(6ED3+D$TVewMFry;ieudZC*8x9yfHbX>N(KWlfl0~z1!83fJZ7<@4Q5o?3^>4EfGm_*(S2M18WhgO*45'
    b'#CX&}tOfo47HT-$@IQu1H=aNH{o*0CHzFlpXpVqvZ-oA4Z_C^{xHOBAVJm?YUnR&}(03Pw^4w#U0D$J;rKqV45KZRD|G9Td+'
    b'Dgwmy3gE?2n`W8{VyZG1PX<*2Fk=dsPykIx7#xMg6{<Q#g#zSE3sohH^H4m4QX0quuF-(CoKH^1ol8#7#%gn0ma9+in~3{CM'
    b'rLfr_T@5s)aBXdTnHfBlq<0@AXRx?Q_UnzC6yRKs)Nqaq9Qj+)<w29kTb}P#FxiEO1XlUO;VLKNQsa_ZM2Oevsaya2&y7jQp'
    b'qK#hH?j=JJd4Fm1A|%<vS0Y<?&Gl8n17EisL7DW8M4zoq(iUW~M|4{+LmBvvnN|s;Ni<6$@fN6c7{45TX)(0eh<n6<nxO%5?'
    b'FBm;kpYtx^Om=?H?N0g4`Uqa<a($~zc235fa(>R7?By=e~gOZ#Y9-aR3=WyR}_tlv2o55r&@)TK!fz~6M|ZESoF)sZc_7%@5'
    b';BmilIy9%*}Obr3q9Tj^SfCm((ba@c~wKlOdlAsH21wsez=`2PIj>JX-;)rv#tuV&s$_jXg6!Zx`$2`B{^VdM<_8(uj@AWo@'
    b'=oR>KXM4}J6d)+zB^z+dT$5`>i*_N@7P)|go039wjvBP2QMN>+gkq3sikE|YfJ?Oj?FO~=E~4y0Dq^Nv25XL(#2``N{fuG{H'
    b';c;|0H<pWUbMK^D(-WCe|W*V^9UR!VD?2iK!GuSdWpn6(6G^F_G$6bNvq|2R&GZ->3(|-<vSea2i4oZ@+c`p-hG)JsPlmn4x'
    b'Dh{gm2-5Q?1`O2^e6c#@b&F&89Sv4nYy3DkeAYk^u%Y2w|ZRNO{{@1{Hy?tLq0Vqdpm3vM<qJ?Cb2QIR%Ih*@`Iz0ncz_QK>'
    b'Zc##Y6cfMTl@b{=LZun*86r7Ad2ttWkb=YoNM5Bz)J-vj?1`1k)G{{6(?H=w4=_2PXVzaIpJ)zQT$kEetSSlfhvQVuce6N(-'
    b'<oZY<)LKrH~t|F$Ripf{z%pTNFFdG1#%Rxnf0OitL@jx<R2ONVh3;3cZOnEdcfHE!p<$)l#`U*Tqr~>HKApA;U?JoGKnrAhe'
    b'FSn!BdiiCxyUVYqPJ0j=7weg07ao-}Uzh98GOTb9YGzO~gPIxC%%EllH8ZH0LCp+mW>7POnmJd^eC2JK0*Fp(nR})2lcmhF-'
    b'ASuCZ`*Qx{d8B-^@_K%Je$w9x05Y@+HLK7T4nb4r{Umqw%CQxvtxIgt0o1f$ira!JFfO$7u{~Q(v7*_pY?o~+TC@B=4Rf=M7'
    b'~M6*>axCWG#5A*%z7MA*Kg+8*4kh=jS8lb(wm*i|>!9tsn1B>gVj6^mOq39h8a!@I=|#NP*%clXXGGEaa18Q;SQ$0#!=@pk~'
    b'd+*aXC>D1+8f*uTr{dNr481i-^ium_v>PkPwRHlO7+n85Sr#DS0a^Y|d+dW)Y=jq&(60Z5g>y#PtJYKtnInrjus*y9nbV$cJ'
    b'X$uzJ7?%G7*chP-2U<7+O*si$QR@~rl!(UML`58|Vx<yls%>*u{h;UPnT4Zq0*4#jpn~2g)k_{jZ@Nu@SngCYOWfQPw--a);'
    b'_%gYVy$)|rljZ7}gMWNxj(*q!<HM0`Jgka6!k&k1-y8j8>t9`#BWnrI=5%-E$NQ5H%-Y*5=^bb+7ip&EU{HoEFt6EaAmJ(0s'
    b'!(u}Y90)`LOMdxgZ)BXfN#~9_tfM5V#lZ1_Dt*ccRoKc4LlrNPN5L62Axz^wIZQ8Xd*HSa1DDTvWk>5geMbg1M1VIkVK{Ran'
    b'q)}nVxCe?$j5IQ&AIyZcDMRIW#Ehnqn;`DsEs!7A~ZKVqFkg5Mp2l0(z8Ka3ZS83x4~tT6Om9-h6p+W~~Mj3pq0ssxdlKaU3'
    b'j|VQIQVh#9Av!E}0S7{|QUv4AnEnpNjMS0}Ll<+Z9SUM!Y?BB>(;-m~Sdm)OJsllU>j1VfDag21bEV!u})XfC=IpAxvM1MYx'
    b'M6avyfDnq9cOJHZL57||%`xa+NJ7^l{`fBKaDjgQ;g9;C$4n6-Aj~Y~J(1;1?YahPTJL@BW9yg(wEwrWai3EVDitP(EMC4j?'
    b';5fni;{n3k?RxV@ul7qv<j4ATM!e_F;%#8Itf8_pSA?@EY@rKUU*bT-`(~lHAi~J^#R#|(NK8#3s)|wREO*{nb<&@{3vz;pY'
    b'}}wZOzI1Ottu1}k>VRDGAwk~5K<1%RUw&tv5=zKCy3MI{w(uZ`TRD2?k*k0u^rO|?iAlrLzWp|B6z)ZId#gfL+$INePP3emb'
    b'FL7h^?Ri&=}5{vRlo|!Jp;Molz&f>A)r`*azT~y1NoEOmg$N1C=YCQ>$o+vQ~h%j$@(;`m(ombg^>WoB!AV4tBjmZ*%G6^&>'
    b'ohzbH<tjj3seM9Z;~Qs4tI0Nb)H2BNir4^VP0HB`9@EN%#AxVBN{?9?IcebKRZR-N>0bSxBI>OwdxBg%&C#dD^RQw+wjvf7o'
    b'Pbbzq4Fi}B-6z2l>288mOXGfcrlv%s)EZDr)(UZgBMx@A%)2Y^*XP!?nDgwPinbsnZq@WYrSNv0}9NFsJP$sidtQuifG_;o1'
    b'rU3v868AjMKiGBB_wZ_vj9dF8sx{-4#%wSqzqj)s^&r)QH{RlN$ViYGS0ie6Doi$6b=>#Yy#8F5Ul*g<7G8Oq!ym?&%(ftwJ'
    b'-ROn?gV(txu8@uaS5gpdFvoiYYIiHpla-`J7lwOy^#sRHZiye(%Pa3^0~qNN^FOUD%SDU8tpQWxT@eZLYv{r+*|Gl%n)`(R8'
    b'{Q&VxW^ofo|Y`(YP1<TW{9$H@dZ7+L!V#!r*9?>TxMfdjyD0t)v7@P8xv<QI^C&KR}Zu<Y=cytvbaHkCZ%sBc90+^eY$~LN='
    b'V>FDMo2?N($>wJi`e&{xH|7T71LA((^p8nBTVfE-cR;NAR!HxD{7-{#dzI`RHREnu&DH@t!cG3KCkO5i1#V*)=(sQ`AI&j`r'
    b'=(kvtnO|udz;DQ-(>S}^ORax8kf_GQ9pSsk3BkVq0J)$wGivR#BBMJFhEwxIZilFROgV;dt1TM;C>-($D>>xG(f3am7BIJqn'
    b'wO5++Fm`9vX@n&>&WeW0Vt_3v1MpA4ecT(;AJhf3Ol1%==m?N&)fC7Lra4#wH%rI8x|SwuS(Lsv`Av@98vyZY!bQGCMKY8ad'
    b'6qoIlDgvbI-q`okr@llYkSxVQm~fZE9qi?2UJQx-ohVe25h(L6~)kdcKd?5C$Mb=Xvl@KN5Vs?b)6;#G|l#ve#6}w{Nf4@r<'
    b'FJ-FZgy=rf+mAt{iDMzARD=1df%4`G)KS*J_donMN)^3|WPY^Sw<rhsZJXw?>paXnPb2RaDMrdGpSylinoX--Bjjr8t|A18|'
    b'&}=*gG>FM`wtAZ#<0;bZ9H7^N>0SxGejiC&7-Ro%Rq1oVr0^#_;nWA}z_7<+EE8YvIu8j2P14jfiofBV&3fYb;3fx^7o6_LA'
    b'glZbpoNE_XEO>l_klCGVhry(JBF<T;o!GiK?Xatl>a9P65$yJ0dekPS-ZG{bDTZ#z|+zgZvF>&0{o2ks_NarbEzs=cu1B^5t'
    b'qAwxP`208yQd(=V0dEm68s*8thZc0+u?P9dEpkhs1rTxx5<WTrvIZbRqedUkL)@KVC%tRgVakM6MbfBPJR9&Uus(5^WXMC5G'
    b'Vs6tJqX6CYE$pQ2Mf1G>dW5U-mZ@9MLNr`yGsGGh>UQ_s!WNYv|Jnz)h1o~0t^Hv>?I>Q0`p4A(F5Q>7C;zWqD&q73N?iGxt'
    b'yz8bz1nkfRY&{XiDH4T0<Q`WjFX$A#l9|4FMlZ71aP$4Z<9HB7)f#gQ!(}WL50o%N71MTiks6@q*y-T?Gx@;r~Y6;dKAsYsC'
    b'G$&p0V<C-<{H{_*LACOZ81`1KdhQ9OjS*3GEu3P*~GEJg1daE3a{PzBC(xvEh=GZ3h_k~|2C#H22M2?}rvF4x?ZB*a>V%Bc_'
    b'>{d*pOc=)RTOTdY1aD)QWb4GM^+{7B(*!_vN)jiILvFFc-3J}``fW=U`rFqqT;w8r9`d50O8k7JIQ9uY|v);vo5=;qP!a1E{'
    b'xOhfN(~_Y$b%t_L73#g2h<YgurP3mZwCf8Puqu;DU^L#F5TW%!TErw8y2pq8UdQ%(Jp(Kx0)?Z9Me+Rn==))Ga?v=jIVQwC;'
    b'?zNpLdr0Nryxrp5Bt)#D^^!9L2wel8}z>*$S<BO%t%1oqdY553_1n`R7yLjv8Y=LvDn~|dd&xvYXW`+3b|EQ%I);$uorCD3p'
    b'VTp8#>GXZ*`Urd~)EE|DJqu=+zi{H3sfJaQA_`58Qp=?n58P(8n=!r4LGIP(p(e8kEqWga#!vD4{_K4N7QGLW2?-I@<qK9qo'
    b'Ix*FTh+m)hE&A3fdJPRASDcYDizQeXRgS$KZfyH4lzu7~Ii+v=qMTR##)(j~N5sC3Y11{||l<3Q(vb;euhp2$FWlsQnG=KdF'
    b'Y*J-?2KItbs(Y#)ZYdTa=)Bs{!b3xtj@Sj1Wpgwf;Ak1P#vO~_~-o$P*_(4c2vI_RK=Jlx6tIg}A3hI7Npn$+$C0+OQ!lP@3'
    b'vkS;EQKDc<MkNZhH&(z_@I=;vJP!Zj=5;!!d7bu}+<!**dXLT1z3UcQJ__}2JA9Hsmk7ivTjLGtnI*y0sS-e@Fkcx=*pPQtg'
    b'PQ|-YxHmLUGKJ?=v;S}Aubj0ys*wNM>zvaQ?eA;XcpUBtQ{f`0t*B)#o`+^?Im^ISKraO-YvT`WOH-<VrzInj{2zCfxTAh-v'
    b'cL*2e1Z~f#0eY15(^0B8!G1ghULQ3~8%e4Jy6AdHoT7UT$CqOEw-=GD~bKR&X{Qdy=ZGLuU*w*`^hAdZ=JG{U5(dsAi-rva*'
    b'H!MxvpCeQ01G8rX*h_Mw4&XkZ^2*oOx8p@Ds9U>_RThX(ecfqiIT9~#)-*}#76rJO$UQtn_Q$H^H`jr;Bl)d@S--FN=kT!YE'
    b'1d*D(qm=Yf`F=AZJpcbG+6qAw$VW)m#Z+jIIM1bRvDoMuyD4Hf3P|Gd3W*A~uA=3yV%{f#HfyO|wL;15o%h20C^tS&gd)p8F'
    b'*{hO#+sb0|cExr#%;a$xXo!x27x=j$>vSqUT0BkUtRgZEqO-4lK^+zFCGcQqAqZsPK{R(;FqDqP3K05C5z(zW>1P812yG@xz'
    b'`<?qg4v@yU@ik#Vgw13E?U6cdZ_j<R85^|^!-Z+?)>t12=ssU{=@eV{{!=r`Tz'
)
PREVIOUS_071_SHA256 = "64598c9ffb2518f69950868d22b44b11143316e25879a69d6c57898587f501b0"


@pytest.fixture
def previous_bytes() -> bytes:
    content = zlib.decompress(base64.b85decode(PREVIOUS_071_B85))
    assert hashlib.sha256(content).hexdigest() == PREVIOUS_071_SHA256
    return content


@pytest.fixture
def upgrade(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, previous_bytes: bytes):
    repo = _repository(tmp_path / "repo")
    unmanaged = (repo / "README.md").read_bytes()
    resources = installer._resource_bytes
    monkeypatch.setattr(installer, "_resource_bytes", lambda name: (
        previous_bytes if name == "toolchain-lock.json" else resources(name)
    ))
    installer.apply_plan(installer.plan_init(repo))
    receipt = installer._git_common_dir(repo) / installer._receipt_path(repo)
    old_installer_receipt = receipt.read_bytes()

    target = _synthetic_published_lock()
    target_bytes = toolchain._canonical_lock_bytes(target)
    monkeypatch.setattr(installer, "_resource_bytes", lambda name: (
        target_bytes if name == "toolchain-lock.json" else resources(name)
    ))
    runtime = _verified_environment(repo)
    target_root = tmp_path / "new-release"
    previous_root = tmp_path / "previous-release"
    target_root.mkdir(mode=0o700)
    previous_root.mkdir(mode=0o700)
    release = target_root / "toolchain-lock.json"
    previous = previous_root / "toolchain-lock.json"
    release.write_bytes(target_bytes)
    previous.write_bytes(previous_bytes)
    wheel = target_root / target["package"]["wheel"]["filename"]
    wheel.write_bytes(b"runtime verification fixture\n")
    monkeypatch.setattr(toolchain, "_package_files", lambda _root: {
        toolchain.EMBEDDED_LOCK: toolchain._canonical_lock_bytes(toolchain._lock_contract(target)),
        toolchain.LEGACY_INSTALLER_V4_LOCK: LEGACY_V4_LOCK,
    })
    verified_wheels = []
    monkeypatch.setattr(toolchain, "_verify_wheel", lambda *args: verified_wheels.append(args))
    monkeypatch.setattr(toolchain, "_verify_runtime", lambda *args: (
        Path(runtime["AGENTIC_VERIFIED_PYTHON"]), runtime
    ))
    # The runtime is synthetic: select its declared profile independently of
    # the test host's architecture/Python ABI, including x86 CI runners.
    monkeypatch.setattr(toolchain, "_runtime_profile_key", lambda: "Darwin-arm64-cpython-314")
    monkeypatch.setattr(toolchain, "_profile_tool", lambda *args: Path("/usr/bin/git"))
    kwargs = dict(
        repo=repo,
        operator_prefix=Path(runtime["AGENTIC_VERIFIED_OPERATOR_PREFIX"]),
        runtime_root=Path(runtime["AGENTIC_VERIFIED_RUNTIME_ROOT"]),
        git=Path("/usr/bin/git"), author_name="Toolchain Test", author_email="test@example.invalid",
        wheel=wheel, trust_root=target_root, release_lock=release,
        bootstrap=True, install_profile="coordination",
        previous_trust_root=previous_root, previous_release_lock=previous,
    )
    return SimpleNamespace(
        repo=repo, kwargs=kwargs, previous=previous, previous_root=previous_root,
        previous_bytes=previous_bytes, target=target, target_bytes=target_bytes,
        target_root=target_root, release=release, receipt=receipt,
        old_installer_receipt=old_installer_receipt, unmanaged=unmanaged,
        verified_wheels=verified_wheels,
    )


def _activate(upgrade, monkeypatch):
    lock, environment = toolchain.verify(**upgrade.kwargs)
    assert lock == upgrade.target and upgrade.verified_wheels
    _activate_verified_environment(monkeypatch, environment)
    return environment


def _snapshot(upgrade):
    result = {
        str(path.relative_to(upgrade.repo)): (path.read_bytes(), path.stat().st_mode)
        for path in upgrade.repo.rglob("*")
        if path.is_file() and ".git" not in path.relative_to(upgrade.repo).parts
    }
    result["trusted-receipt"] = (upgrade.receipt.read_bytes(), upgrade.receipt.stat().st_mode)
    return result


def test_genuine_071_receipt_is_data_not_a_current_runtime_contract(upgrade):
    with pytest.raises(toolchain.VerificationError, match="install profile is invalid"):
        toolchain._load_lock(upgrade.previous_bytes)
    content, _, _ = toolchain._previous_release_receipt(upgrade.previous_root, upgrade.previous)
    assert content == upgrade.previous_bytes
    # Without the explicit old trust, the original fail-closed behavior remains.
    ordinary = {k: v for k, v in upgrade.kwargs.items() if not k.startswith("previous_")}
    with pytest.raises(toolchain.VerificationError):
        toolchain.verify(**ordinary)


def test_authenticated_upgrade_preserves_receipt_and_repeats_unchanged(upgrade, monkeypatch):
    environment = _activate(upgrade, monkeypatch)
    assert environment["AGENTIC_VERIFIED_REPO_LOCK_STATE"] == "migration-existing"
    assert environment["AGENTIC_VERIFIED_REPO_LOCK_SHA256"] == PREVIOUS_071_SHA256
    installer.apply_plan(installer.plan_init(upgrade.repo))
    assert (upgrade.repo / ".agents/toolchain-lock.json").read_bytes() == upgrade.target_bytes
    assert upgrade.receipt.read_bytes() != upgrade.old_installer_receipt
    assert (upgrade.repo / "README.md").read_bytes() == upgrade.unmanaged
    after = _snapshot(upgrade)
    repeated = _activate(upgrade, monkeypatch)
    assert repeated["AGENTIC_VERIFIED_REPO_LOCK_STATE"] == "present"
    assert installer.plan_init(upgrade.repo).status == "unchanged"
    assert _snapshot(upgrade) == after


@pytest.mark.parametrize("payload", [b"modified", LEGACY_V4_LOCK, None])
def test_upgrade_refuses_unrelated_or_missing_repository_lock(upgrade, payload):
    path = upgrade.repo / ".agents/toolchain-lock.json"
    path.unlink() if payload is None else path.write_bytes(payload)
    before = _snapshot(upgrade)
    with pytest.raises(toolchain.VerificationError, match="previous release receipt"):
        toolchain.verify(**upgrade.kwargs)
    assert _snapshot(upgrade) == before


@pytest.mark.parametrize("mutation", ["trailing-byte", "placeholder", "malformed", "missing"])
def test_previous_receipt_must_be_canonical_published_data(upgrade, mutation):
    if mutation == "missing":
        upgrade.previous.unlink()
    elif mutation == "trailing-byte":
        upgrade.previous.write_bytes(upgrade.previous_bytes + b" ")
    elif mutation == "placeholder":
        previous = json.loads(upgrade.previous_bytes)
        previous["package"]["wheel"]["sha256"] = "0" * 64
        upgrade.previous.write_bytes(toolchain._canonical_lock_bytes(previous))
    else:
        upgrade.previous.write_bytes(b"{}\n")
    # Isolate receipt validation: matching repository bytes must not let an
    # invalid operator receipt through by falling back to a mismatch refusal.
    if upgrade.previous.exists():
        (upgrade.repo / ".agents/toolchain-lock.json").write_bytes(upgrade.previous.read_bytes())
    before = _snapshot(upgrade)
    with pytest.raises((OSError, toolchain.VerificationError)):
        toolchain.verify(**upgrade.kwargs)
    assert _snapshot(upgrade) == before


def test_previous_compatibility_never_weakens_target_profile_validation(upgrade):
    target = deepcopy(upgrade.target)
    profile = next(iter(target["runtime_profiles"].values()))
    profile["install_profiles"]["operator"]["entrypoints"] = []
    upgrade.release.write_bytes(toolchain._canonical_lock_bytes(target))
    with pytest.raises(toolchain.VerificationError, match="install profile is invalid"):
        toolchain._operator_release_receipt(upgrade.target_root, upgrade.release)
    with pytest.raises(toolchain.VerificationError, match="install profile is invalid"):
        toolchain.verify(**upgrade.kwargs)
    assert not upgrade.verified_wheels


def test_operator_directory_cannot_admit_repository_supplied_provenance(upgrade):
    unknown = json.loads(upgrade.previous_bytes)
    unknown["package"]["reviewed_source"]["commit"] = "f" * 40
    content = toolchain._canonical_lock_bytes(unknown)
    # Still canonical and published-looking; both locations agree. Only the
    # authenticated replacement's historical digest admission must refuse it.
    toolchain._require_published_package(toolchain._load_lock_provenance(content))
    upgrade.previous.write_bytes(content)
    (upgrade.repo / ".agents/toolchain-lock.json").write_bytes(content)
    before = _snapshot(upgrade)
    with pytest.raises(toolchain.VerificationError, match="not an admitted published receipt"):
        toolchain.verify(**upgrade.kwargs)
    assert not upgrade.verified_wheels and _snapshot(upgrade) == before


@pytest.mark.parametrize("version", ["0.7.0", "0.7.1", "0.7.2rc1", "0.07.2"])
def test_upgrade_requires_a_strictly_newer_numeric_release(upgrade, version):
    replacement = deepcopy(upgrade.target)
    replacement["package"]["version"] = version
    replacement["package"]["wheel"]["filename"] = f"multi_agentic-{version}-py3-none-any.whl"
    upgrade.release.write_bytes(toolchain._canonical_lock_bytes(replacement))
    before = _snapshot(upgrade)
    with pytest.raises(toolchain.VerificationError, match="newer|numeric release versions"):
        toolchain._detached_release_lock(
            upgrade.repo, upgrade.target_root, upgrade.release, bootstrap=True,
            legacy_bootstrap_lock=LEGACY_V4_LOCK, previous_release_bytes=upgrade.previous_bytes,
        )
    assert _snapshot(upgrade) == before


def test_identical_previous_and_replacement_bytes_are_not_an_upgrade(upgrade):
    (upgrade.repo / ".agents/toolchain-lock.json").write_bytes(upgrade.target_bytes)
    with pytest.raises(toolchain.VerificationError, match="must be newer"):
        toolchain._detached_release_lock(
            upgrade.repo, upgrade.target_root, upgrade.release, bootstrap=True,
            legacy_bootstrap_lock=LEGACY_V4_LOCK, previous_release_bytes=upgrade.target_bytes,
        )


def test_release_order_compares_numeric_components(previous_bytes):
    for version in ("0.7.2", "0.7.10", "0.10.0", "1.0.0"):
        toolchain._require_newer_release(previous_bytes, {"package": {"version": version}})


@pytest.mark.parametrize("missing", [None, "previous_trust_root", "previous_release_lock"])
def test_direct_verify_enforces_previous_option_boundary_before_io(upgrade, monkeypatch, missing):
    kwargs = dict(upgrade.kwargs)
    if missing is None:
        kwargs["bootstrap"] = False
    else:
        del kwargs[missing]
    monkeypatch.setattr(toolchain, "_require_platform", lambda: pytest.fail("verification IO reached"))
    with pytest.raises(toolchain.VerificationError, match="required together|exact init"):
        toolchain.verify(**kwargs)


def test_detached_receipt_boundary_refuses_upgrade_outside_bootstrap(upgrade):
    with pytest.raises(toolchain.VerificationError, match="requires exact init"):
        toolchain._detached_release_lock(
            upgrade.repo, upgrade.target_root, upgrade.release, bootstrap=False,
            legacy_bootstrap_lock=LEGACY_V4_LOCK, previous_release_bytes=upgrade.previous_bytes,
        )


def test_repository_overlap_is_refused_before_reading_previous_receipt(upgrade, monkeypatch):
    monkeypatch.setattr(toolchain, "_previous_release_receipt",
                        lambda *args: pytest.fail("untrusted receipt read reached"))
    kwargs = {**upgrade.kwargs, "previous_trust_root": upgrade.repo,
              "previous_release_lock": upgrade.repo / "toolchain-lock.json"}
    with pytest.raises(toolchain.VerificationError, match="disjoint"):
        toolchain.verify(**kwargs)


@pytest.mark.parametrize("root", ["repo", "git", "runtime_root", "operator_prefix", "trust_root"])
def test_previous_root_must_be_separate_from_every_other_bound_root(upgrade, root):
    parent = upgrade.repo / ".git" if root == "git" else upgrade.kwargs[root]
    previous_root = parent / "previous-release"
    previous_root.mkdir(mode=0o700)
    previous = previous_root / "toolchain-lock.json"
    previous.write_bytes(upgrade.previous_bytes)
    kwargs = {**upgrade.kwargs, "previous_trust_root": previous_root,
              "previous_release_lock": previous}
    with pytest.raises(toolchain.VerificationError, match="disjoint"):
        toolchain.verify(**kwargs)


@pytest.mark.parametrize("storage", ["git-dir", "common-dir"])
def test_previous_root_is_disjoint_from_external_linked_worktree_git_storage(
    upgrade, tmp_path, storage,
):
    linked = tmp_path / "linked"
    _git(upgrade.repo, "worktree", "add", "--detach", str(linked))
    original_git_dir = Path(_git(linked, "rev-parse", "--absolute-git-dir").stdout.strip())
    common_dir = upgrade.repo / ".git"
    # Separate the per-worktree directory from the common directory too, so
    # each guard has an independent counterexample and cannot mask the other.
    git_dir = tmp_path / "external-worktree-git"
    original_git_dir.rename(git_dir)
    (linked / ".git").write_text(f"gitdir: {git_dir}\n")
    (git_dir / "commondir").write_text(str(common_dir) + "\n")
    assert Path(_git(linked, "rev-parse", "--absolute-git-dir").stdout.strip()) == git_dir
    assert Path(_git(linked, "rev-parse", "--git-common-dir").stdout.strip()) == common_dir
    (linked / ".agents").mkdir()
    (linked / ".agents/toolchain-lock.json").write_bytes(upgrade.previous_bytes)
    root = (git_dir if storage == "git-dir" else common_dir) / "previous-release"
    root.mkdir(mode=0o700)
    receipt = root / "toolchain-lock.json"
    receipt.write_bytes(upgrade.previous_bytes)
    kwargs = {**upgrade.kwargs, "repo": linked, "previous_trust_root": root,
              "previous_release_lock": receipt}
    with pytest.raises(toolchain.VerificationError, match="disjoint"):
        toolchain.verify(**kwargs)


@pytest.mark.parametrize("mutation", ["symlink", "hardlink", "file-mode", "root-mode"])
def test_previous_receipt_retains_link_and_permission_guards(upgrade, mutation):
    if mutation == "symlink":
        original = upgrade.previous_root / "original.json"
        upgrade.previous.rename(original)
        upgrade.previous.symlink_to(original)
    elif mutation == "hardlink":
        os.link(upgrade.previous, upgrade.previous_root / "alias.json")
    elif mutation == "file-mode":
        upgrade.previous.chmod(0o666)
    else:
        upgrade.previous_root.chmod(0o777)
    with pytest.raises((OSError, toolchain.VerificationError)):
        toolchain.verify(**upgrade.kwargs)


@pytest.mark.parametrize("mutation", ["receipt", "root", "partial-binding"])
def test_changed_prior_trust_is_rechecked_before_installer_mutation(upgrade, monkeypatch, mutation):
    environment = _activate(upgrade, monkeypatch)
    plan = installer.plan_init(upgrade.repo)
    before = _snapshot(upgrade)
    if mutation == "receipt":
        upgrade.previous.write_bytes(upgrade.previous_bytes + b" ")
    elif mutation == "root":
        previous_name = upgrade.previous_root.with_name("displaced-release")
        upgrade.previous_root.rename(previous_name)
        upgrade.previous_root.mkdir(mode=0o700)
        upgrade.previous.write_bytes(upgrade.previous_bytes)
    else:
        assert "AGENTIC_VERIFIED_PREVIOUS_RELEASE_ROOT_IDENTITY" in environment
        monkeypatch.delenv("AGENTIC_VERIFIED_PREVIOUS_RELEASE_ROOT_IDENTITY")
    with pytest.raises((installer.InstallerError, context.VerifiedContextError)):
        installer.apply_plan(plan)
    assert _snapshot(upgrade) == before


def test_child_root_identity_recheck_detects_safe_mode_change_without_receipt_drift(
    upgrade, monkeypatch,
):
    _activate(upgrade, monkeypatch)
    plan = installer.plan_init(upgrade.repo)
    before = _snapshot(upgrade)
    receipt_identity = context._regular_identity(upgrade.previous)
    # Both modes pass the no-group-write safety rule. The receipt's inode,
    # content and metadata stay identical, isolating the root identity guard.
    upgrade.previous_root.chmod(0o750)
    assert context._regular_identity(upgrade.previous) == receipt_identity
    context._require_config_binding("AGENTIC_VERIFIED_PREVIOUS_RELEASE_LOCK")
    with pytest.raises(context.VerifiedContextError, match="trust root changed"):
        context._require_previous_release_binding()
    with pytest.raises(context.VerifiedContextError, match="trust root changed"):
        installer.apply_plan(plan)
    assert _snapshot(upgrade) == before


@pytest.mark.parametrize("fault_after", ["lock", "manifest", "receipt"])
def test_mid_transaction_trust_change_restores_files_and_installer_receipt(upgrade, monkeypatch, fault_after):
    _activate(upgrade, monkeypatch)
    plan = installer.plan_init(upgrade.repo)
    before = _snapshot(upgrade)
    replace = installer._replace_at
    changed = False
    forward_after_drift = []
    target = {
        "lock": Path(".agents/toolchain-lock.json"),
        "manifest": installer.MANIFEST_PATH,
        "receipt": installer._receipt_path(upgrade.repo),
    }[fault_after]
    original_binding = context._previous_release_values()
    original_lock = os.open(upgrade.repo / ".agents/toolchain-lock.json", os.O_RDONLY | os.O_NOFOLLOW)
    old_identity = os.fstat(original_lock)
    recovery_scopes = []
    activate = installer._activate_init_recovery

    def capture(scope, journal):
        activate(scope, journal)
        recovery_scopes.append((scope, journal))
        # Public callers remain strict even inside the private scope.
        with pytest.raises(context.VerifiedContextError, match="previous release receipt data changed"):
            context.require_verified_repo(upgrade.repo)

    monkeypatch.setattr(installer, "_activate_init_recovery", capture)

    def disturb(root, relative, *args, **kwargs):
        nonlocal changed
        if changed and args[0] == next((c.after for c in plan.changes if c.path == relative), None):
            forward_after_drift.append(relative)
        result = replace(root, relative, *args, **kwargs)
        if not changed and relative == target:
            changed = True
            upgrade.previous.write_bytes(upgrade.previous_bytes + b" ")
        return result

    monkeypatch.setattr(installer, "_replace_at", disturb)
    try:
        with pytest.raises(installer.InstallerError, match="previous release receipt data changed") as error:
            installer.apply_plan(plan)
        assert changed and _snapshot(upgrade) == before
        assert "installer-owned state restored" in str(error.value)
        assert "ordinary verification failed" in str(error.value)
        assert "rollback incomplete" not in str(error.value)
        assert upgrade.previous.read_bytes() == upgrade.previous_bytes + b" "
        assert context._previous_release_values() == original_binding
        assert forward_after_drift == []
        lock = upgrade.repo / ".agents/toolchain-lock.json"
        assert lock.stat().st_ino != old_identity.st_ino
        assert os.environ["AGENTIC_VERIFIED_REPO_LOCK_MARKER"] == context._file_marker(lock.stat())
        with pytest.raises(context.VerifiedContextError, match="previous release receipt data changed"):
            context.require_verified_repo(upgrade.repo)
        scope, journal = recovery_scopes[0]
        assert not scope.active and not scope.journal and context._init_recovery is None
        with pytest.raises(context.VerifiedContextError, match="changed or expired"):
            context._require_verified_repo_for_recovery(upgrade.repo, scope, plan, scope.roots, journal[0])
    finally:
        os.close(original_lock)


def test_failure_after_receipt_update_restores_the_complete_prior_install(upgrade, monkeypatch):
    _activate(upgrade, monkeypatch)
    plan = installer.plan_init(upgrade.repo)
    before = _snapshot(upgrade)
    replace = installer._replace_at
    preflight = installer._preflight_repository_preconditions
    receipt_changed = False

    def observe(root, relative, *args, **kwargs):
        nonlocal receipt_changed
        result = replace(root, relative, *args, **kwargs)
        if relative == installer._receipt_path(upgrade.repo):
            receipt_changed = True
        return result

    def fail_after_receipt(*args, **kwargs):
        if receipt_changed:
            raise installer.InstallerError("injected failure after receipt replacement")
        return preflight(*args, **kwargs)

    monkeypatch.setattr(installer, "_replace_at", observe)
    monkeypatch.setattr(installer, "_preflight_repository_preconditions", fail_after_receipt)
    with pytest.raises(installer.InstallerError, match="injected failure"):
        installer.apply_plan(plan)
    assert receipt_changed and _snapshot(upgrade) == before
    assert context.require_verified_repo(upgrade.repo) == upgrade.repo
    assert context._init_recovery is None


def test_installer_still_refuses_drift_and_profile_conversion(upgrade, monkeypatch):
    _activate(upgrade, monkeypatch)
    with pytest.raises(installer.InstallerError, match="profile conflict"):
        installer.plan_init(upgrade.repo, profile="review")
    managed = upgrade.repo / ".agents/README.md"
    managed.write_bytes(managed.read_bytes() + b"unreviewed edit\n")
    before = _snapshot(upgrade)
    with pytest.raises(installer.InstallerError):
        installer.plan_init(upgrade.repo)
    assert _snapshot(upgrade) == before


def _launcher_args(upgrade, previous_options, tool, forwarded):
    args = []
    for name in ("repo", "operator_prefix", "runtime_root", "git", "author_name",
                 "author_email", "wheel", "trust_root", "release_lock", "install_profile"):
        args.extend(["--" + name.replace("_", "-"), str(upgrade.kwargs[name])])
    for name in previous_options:
        args.extend(["--" + name.replace("_", "-"), str(upgrade.kwargs[name])])
    return [*args, tool, "--", *forwarded]


@pytest.mark.parametrize("options", [("previous_trust_root",), ("previous_release_lock",)])
def test_partial_cli_options_refuse_before_verification(upgrade, monkeypatch, options):
    monkeypatch.setattr(toolchain, "verify", lambda *args, **kwargs: pytest.fail("verifier reached"))
    args = _launcher_args(upgrade, options, "agentic-task", ["init", str(upgrade.repo), "--apply"])
    assert toolchain.main(args) == 1


@pytest.mark.parametrize("command", ["verify", "dry-run", "list", "uninit", "repeated-apply"])
def test_prior_trust_options_are_confined_to_exact_init_apply(upgrade, monkeypatch, command):
    tool = "verify" if command == "verify" else "agentic-task"
    forwarded = {
        "verify": [], "dry-run": ["init", str(upgrade.repo)],
        "list": ["list", str(upgrade.repo)], "uninit": ["uninit", str(upgrade.repo), "--apply"],
        "repeated-apply": ["init", str(upgrade.repo), "--apply", "--apply"],
    }[command]
    monkeypatch.setattr(toolchain, "verify", lambda *args, **kwargs: pytest.fail("verifier reached"))
    args = _launcher_args(upgrade, ("previous_trust_root", "previous_release_lock"), tool, forwarded)
    assert toolchain.main(args) == 1


def test_exact_cli_request_forwards_both_previous_receipt_bindings(upgrade, monkeypatch):
    observed = []

    def capture(*args, **kwargs):
        observed.append(kwargs)
        raise toolchain.VerificationError("fixture stops before execution")

    monkeypatch.setattr(toolchain, "verify", capture)
    args = _launcher_args(upgrade, ("previous_trust_root", "previous_release_lock"),
                          "agentic-task", ["init", str(upgrade.repo), "--apply", "--json"])
    assert toolchain.main(args) == 1
    assert observed == [{"bootstrap": True, "install_profile": "coordination",
                         "previous_trust_root": upgrade.previous_root,
                         "previous_release_lock": upgrade.previous}]


@pytest.mark.parametrize("binding", [
    "runtime", "python", "git", "config", "head", "release", "root", "parent", "target", "target-identity",
    "previous-root", "previous-inode", "previous-mode", "previous-hardlink", "expected-tuple",
])
def test_receipt_data_drift_never_bypasses_recovery_critical_binding(
    upgrade, monkeypatch, tmp_path, binding,
):
    _activate(upgrade, monkeypatch)
    plan = installer.plan_init(upgrade.repo)
    original = installer._replace_at
    at_failure = None
    reverse_calls = []
    external = b"external concurrent bytes\n"
    lock = upgrade.repo / ".agents/toolchain-lock.json"
    structural = {}
    root_saved = None
    target = plan.changes[-1] if binding in {"target", "target-identity"} else next(
        change for change in plan.changes if change.path == Path(".agents/toolchain-lock.json")
    )
    # The late target case owns several entries; only the replaced artifact
    # is unowned. Earlier entries may restore through their still-valid roots.
    diagnostic = {
        "runtime": "verified Git configuration changed",
        "python": "verified operator Python changed",
        "git": "verified Git executable changed",
        "config": "verified Git configuration changed",
        "head": "repository HEAD changed after planning",
        "release": "verified Git configuration changed",
        "root": "command repository differs",
        "parent": "verified repository lock parent changed",
        "target": "managed artifact changed before rollback|target changed after planning",
        "target-identity": "managed artifact changed before rollback",
        "previous-root": "previous release trust root changed",
        "previous-inode": "previous release receipt identity changed",
        "previous-mode": "previous release receipt identity changed",
        "previous-hardlink": "previous release trust root changed|previous release receipt identity changed",
        "expected-tuple": "recovery binding changed or expired",
    }[binding]

    def disturb(root, relative, content, metadata, **kwargs):
        nonlocal at_failure, root_saved
        if at_failure is not None:
            reverse_calls.append(relative)
        marker = original(root, relative, content, metadata, **kwargs)
        if relative != target.path or at_failure is not None:
            return marker
        upgrade.previous.write_bytes(upgrade.previous_bytes + b" ")
        if binding in {"runtime", "config", "release"}:
            path = {
                "runtime": Path(os.environ["AGENTIC_VERIFIED_RUNTIME_LIBRARY_PATH"]),
                "config": upgrade.repo / ".git/config",
                "release": upgrade.release,
            }[binding]
            path.write_bytes(path.read_bytes() + external)
            structural[path] = path.read_bytes()
        elif binding in {"python", "git"}:
            # Mutate this disposable fixture's bound expected executable
            # identity, never the host executable itself.
            name = "AGENTIC_VERIFIED_PYTHON_IDENTITY" if binding == "python" else "AGENTIC_VERIFIED_GIT_EXECUTABLE_IDENTITY"
            monkeypatch.setenv(name, os.environ[name] + ":changed")
        elif binding == "head":
            tree = _git(upgrade.repo, "rev-parse", "HEAD^{tree}").stdout.strip()
            other = _git(upgrade.repo, "commit-tree", tree, "-m", "concurrent head").stdout.strip()
            _git(upgrade.repo, "update-ref", "HEAD", other)
        elif binding == "root":
            root_saved = upgrade.repo.with_name("displaced-repo")
            upgrade.repo.rename(root_saved)
            upgrade.repo.mkdir()
        elif binding == "parent":
            (upgrade.repo / ".agents").chmod(0o700)
        elif binding in {"target", "target-identity"}:
            # Distinguish changed bytes from an independently replaced inode
            # whose bytes and required metadata still match the applied file.
            replacement = tmp_path / "external-receipt"
            replacement.write_bytes(external if binding == "target" else content)
            installer._write_extended_attributes(replacement, metadata.xattrs)
            replacement.chmod(metadata.mode)
            os.utime(replacement, ns=(metadata.atime_ns, metadata.mtime_ns))
            os.replace(replacement, upgrade.receipt)
        elif binding == "previous-root":
            upgrade.previous_root.chmod(0o750)
        elif binding == "previous-inode":
            upgrade.previous.rename(tmp_path / "old-receipt")
            upgrade.previous.write_bytes(upgrade.previous_bytes + b" ")
        elif binding == "previous-mode":
            upgrade.previous.chmod(0o600)
        elif binding == "previous-hardlink":
            os.link(upgrade.previous, tmp_path / "receipt-alias")
        else:
            monkeypatch.setenv("AGENTIC_VERIFIED_PREVIOUS_RELEASE_LOCK_SHA256", "0" * 64)
        at_failure = _snapshot(upgrade) if binding != "root" else True
        return marker

    monkeypatch.setattr(installer, "_replace_at", disturb)
    try:
        with pytest.raises(installer.InstallerError, match=diagnostic) as error:
            installer.apply_plan(plan)
        assert "rollback incomplete or uncertain" in str(error.value)
        assert "installer-owned state restored" not in str(error.value)
        assert at_failure is not None
        if binding in {"target", "target-identity"}:
            assert upgrade.receipt.read_bytes() == (external if binding == "target" else target.after)
            assert set(reverse_calls) == {change.path for change in plan.changes[:-1]}
            assert lock.read_bytes() == upgrade.previous_bytes
        elif binding != "root":
            assert _snapshot(upgrade) == at_failure
            assert reverse_calls == []
        else:
            assert list(upgrade.repo.iterdir()) == [] and reverse_calls == []
            assert (root_saved / ".agents/toolchain-lock.json").read_bytes() == upgrade.target_bytes
        for path, content in structural.items():
            assert path.read_bytes() == content
        assert upgrade.previous.read_bytes() == upgrade.previous_bytes + b" "
        assert context._init_recovery is None
        with pytest.raises(context.VerifiedContextError):
            context.require_verified_repo(upgrade.repo)
    finally:
        if root_saved is not None:
            upgrade.repo.rmdir()
            root_saved.rename(upgrade.repo)


def test_one_shot_post_receipt_installer_error_restores_and_reverifies(upgrade, monkeypatch):
    _activate(upgrade, monkeypatch)
    plan = installer.plan_init(upgrade.repo)
    before = _snapshot(upgrade)
    original = installer._write_extended_attributes_fd
    count = 0

    def fail(descriptor, display, attributes):
        nonlocal count
        original(descriptor, display, attributes)
        if display == upgrade.receipt:
            count += 1
            if count == 2:
                raise installer.InstallerError("one-shot post-receipt metadata failure")

    monkeypatch.setattr(installer, "_write_extended_attributes_fd", fail)
    with pytest.raises(installer.InstallerError, match="one-shot post-receipt metadata failure") as error:
        installer.apply_plan(plan)
    assert count == 4
    assert "installer-owned state restored" in str(error.value)
    assert "ordinary verification failed" not in str(error.value)
    assert _snapshot(upgrade) == before
    assert context.require_verified_repo(upgrade.repo) == upgrade.repo


def test_forged_or_replayed_init_plan_has_no_receipt_recovery_authority(upgrade, monkeypatch):
    from dataclasses import replace

    _activate(upgrade, monkeypatch)
    plan = installer.plan_init(upgrade.repo)
    before = _snapshot(upgrade)
    with pytest.raises(installer.InstallerError, match="initialization requires its authenticated plan"):
        installer.apply_plan(replace(plan))
    assert _snapshot(upgrade) == before
    # Actual plan remains independent of the forged object.
    original = installer._replace_at
    fired = False

    def fail(root, relative, *args, **kwargs):
        nonlocal fired
        result = original(root, relative, *args, **kwargs)
        if not fired and relative == Path(".agents/toolchain-lock.json"):
            fired = True
            raise installer._MutationAppliedError("actual failed apply", result)
        return result

    monkeypatch.setattr(installer, "_replace_at", fail)
    with pytest.raises(installer.InstallerError, match="actual failed apply"):
        installer.apply_plan(plan)
    assert _snapshot(upgrade) == before
    with pytest.raises(installer.InstallerError, match="initialization requires its authenticated plan"):
        installer.apply_plan(plan)
    assert _snapshot(upgrade) == before
