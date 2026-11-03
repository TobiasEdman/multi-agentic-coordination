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
# Genuine toolchain-lock.json asset of the published GitHub release v0.7.6
# (tag 19aba911f597577fb99048aaca3a829f567d5bae), zlib-compressed and base85-encoded.
PREVIOUS_076_B85 = (
    b'c-rk;O>Y}XlD+#^G<0s#nUUXfYhW7K!|bhrJuC)9WM-sQ(-cXNlx<<q|9xLll0`}sMarH9dZujnL#(Q-sEEiH?`381pC5ku>'
    b'1tE1<%VaUWxW}ei>tr<bY-r7?gv&}e&<huPyUG?@xg*``cGFkxAW~V!J)-=D7$m}*=uR@;nVf@+xhsg4Rd+C3O5+qAa%A~F6'
    b'ZT%hsAVt_i%ML<C@9&equCKDNvGTa!9sSTZo-$#Ru^*rVvXEF;`!saZRa~5=SSk;-^#%UG0Ya<H4@Ad>-TrZo66Du8ZtjSC%'
    b'(7L$~)zC(fL-ZY~8ELdz*B8<`6mj+C17p}NfSWbRs4%gwM|uJ8Kw*W2xC^OuhwKMmXK+dRd<AAeisfj7U_8(w@oaM%<lJ&kk'
    b'wc{X2`-)B#cpQU79NO>Qr6)u`g)G38#bFv|akecfMshWI?EwJJsO$5d&N-7;b{$5zsG)(<txV~JA%=eukH(6?hpPrc$*eD;H'
    b'X12*`)}>{ah>{N}6!zJNMy|q+niArX#Z{lJFUGr=R4Gr7x}OX?kIWuCGTB)+S>2h*V!4nBFYcyauIEoz-pH0KZ~4irN3(J8z'
    b'kmJhm%sk<+b{RV=4@eSaV=M}&cOgqIpxxjF1m#1a|{Xr_PzwKb55=~{Gh9;e$QBp`#=Bn>#u+7gL>@@MdO*W(OTyqg^bgws8'
    b'm}hR_mw=1?_Ru7>JRVNt^6E?iIP}{Xy}(>$}-%IV`rD>Gta``79^zbcFwstF<8at*{u86m_M{E^DL&&Wft3+8kSxDf$Mp5E)'
    b'VX<8PO%*<3!${Bdw^VWqZs_~wfQOIaBctIlFfi<OPFtP0mAO&7A(hf;#BLHW{8d6-P!^66lrGCL~<&Pa~EO|4MV3W?#QL`MO'
    b'cLN%o76}gZi=2LdYN90YYCPY#Xnfl>j^hdy%^+cJK<?W(Bf!6Ne;C3ytm!3Y0qTt{yHi=Dln2j1iVZl@uRhnuND=F6^PKq&b'
    b'HId<HIKk7s^RCvo*Ki}V)q2@)zInpDzw-Lau$b`r#@k6*-EFUzi;2;8f9mk<_Ij7dyuF`ld)ZmmQu{HU&#q;@k~I!5Zs+qCZ'
    b'XFhzEzjpKO?ZH+<+=`wmpACQuXX63;}&(;Y}Z4+?LY2D_~YmOGk4i{pL{s@zk7%JFb|WlEb-6ccG%us{e1k4EpL9m+B@|3!<'
    b'&5Fu6Z~9-@kplXU5eMPGA7%C694vM`>+%@o67ny&W2t?U7^8;HQr;p{br~#1zqd`1^*-a`Sbj^-Rrn5kG*Ty|MQ4&tux8h@>'
    b'NpNN3@yO2U7Uh)S7Yt4GF#;#dQ!ldjfU@}^g|>N(KWv%&v(ez&V<36H5<z4H=TvUARGwnQY!Wt#{f0f-i%3cw~zJQK<5C?=T'
    b'{g&O|6c%1zbv2)3xNzV*ILf@^n%TH@wUEh6Y5cWozI5oxZT^#g;^I+Z+3}rMP9dp|P*bB1(_?Jim=c9gBxXefRgo=oVcTCkB'
    b'wP~iQAf_sFaWFtsV$cWylQD>P!r%tME>tz(I=KYi5-RF7&Qmc5rL-zQEN;MB&L@L$?~>EeSZ(gga`ox^0`V}&#7xc9zFvlpx'
    b';*=w3%LTEbtN`{YgVYHsb&)J6qOiBs)NqaX4G9u)<w29kVC-@i7(H85HtlZo1`jf#Z^cJEw(ZEnpZ-Or8bm(6tEIdF%cN89B'
    b'LV2<yf6``OX7pd3=(A#_PKu;`rJ9SP%aHPC(KvGgBfYf6N&a$GQ#%;5V2ADi-8^C?F<?5V8_}aSqf?j1^*lSh_eMCcy0pg+B'
    b't8G-@yEs@EQLqa<ZwCjp=;5|H&-0Dzz@-ZU2qPKtJqQ@=MLcV)%vjjX>j7LUUq4C>NJ5Wv~A)gBDQXGjIIMHeGRN01Un8tJY'
    b'=tRYiFLUu>RUIyR+#VK801at@{mPQglb&3X|1NU?mqXkD|!E~S;$Z1<)jLnr5@D5YZC-@w3e#7T)fzI7OzHGnO+Zdu(;LDxu'
    b'J=X$72v4SL8aR9fi7#3-lv{0)p$^Fu$VBG|;t})TmWU~#xVS*^a*z*jsWt^ZEGWGZWtTnZrf(UnIU<NbqQLtZ#U5@J2N4oT*'
    b'BZQNac@=Jm;V0nigo7^I0Rt$EFGZ07(cy6;>w(dn@Ojx%Qd*(<OYMjdhR3pT&^cwG|TI!KC-*XX85#t?WEOmK9sx3Zbjhk94'
    b'2`<%r^$Pf8|lGiRt`#I1v3K)f}njNHyO>HLtb)z93+LiJEGEIpUkrz-0urjjEX3yh{eq&fuAaLLlXBYZ(j&zOJqxtc<c}bYD'
    b'q}{$gKePt7S*j*$BTM?u0f+*nj9jlHo|F#=F*mBP-$jJ^&7cBNDWm8$imukT$j()y9skF<WI^&_qS&!P3t{Cx{*x?C^5&*Kk'
    b'+ps+f+80GPlZ~<$ZkWk7YXMIA^1BbI7bO!hi@35=L>8N7zl{vEq^%Fz`z;ijMC=j4rnkybiChUM?@MQsC^n{Q{!vZMN(%(r4'
    b'<`%WmNvHzo)gb&vVeKyXp;Br!%$M8AYQ6kC?C$dOsnZ_C#>IN(*o8;s%$Mc*cNrJXM>R95nNiJ*YGzb3qna7j%&2BYH8ZN2Q'
    b'O%sIX1?&YTmy(sYMBS6@q?wzi%n0fId9u?ee-;?)6I&vLmuYC_HMT2PrDt1&#TP-wl^HS9u~V4dU5Q2&(^Hq6nPwMe<Roa>!'
    b'Q2OR=P0{+rD0Ie!IW!(A>-$naNivw_DD0nXLs+HGGyC9^(4oZc}Zi5Bz+>ye`+??(+L1YU{`QllnRPCOsc~FWvjbH{gk~wUG'
    b'kFNha%pido1f$EFsSfCZ|S06@)}jj;)cQ&9%3qp*LM;bt|L{#x&GgW03a`zJkalA8~C4JPpNIdR}4{yaU%wBF(8Q)BGyGX+v'
    b'*a4$fTt=ggrr{-EkG4^-_s~Ge^Wik!yfV(zP_+6k4eT`rbauCOD#SISk5e8*np7Cr#w`i)dnZU&q5pL>Hiwq9hnj4666H&TJ'
    b'vH`>aKF+pP6Tm9EYy#Ho+wfTypJxxb*WvB?WVw3b;BTLqqaXIf_;6%49#+MkVK39RZ@GT9qp&W^k+p;uG2LDH@!{kHv!2|Bd'
    b'IK8EMVhHO7?dFk%xkt9NO%ghDioZgng_$Kkd9FFV82io;9E83J@vT1*zsxDo@w3whU#agfro?3DHH<Mpp(j~RwVQ-zeGj>u3'
    b'?WvR*`as@ML0bKz+ItlBl#kZrU|(uFte>cj_y~si+A;x24$E92yjLO|cde6*sUV3l~yAu`Wn02r;k&0X<4AI1yFl6~BF3tvW'
    b'lpx1V2)tkqy*A!mj{HAZJDj)Mg=EKQdPG2>J-2&cD(am;HS3mBuSS#|DnbprceU#q&}#bOC4k~%@+y;$ygjZGXdiEl&9FvO%'
    b'U2)s!r_MY1X%|+MZQv!E&z#Y(uLO>cwW#}|w3G9sZA-k$|-#HCw2TcQAUkx2lrNcsfP~l<Jq356DQG-ei8aW|-?ZbC^XMF_F'
    b'<0cfdg|;+4kpM7Nv3;S2h+Jz994B~xJVAK7U2op$)qd%O{8Ycqi1*xCyba8jHB?sSigY%GEp$QaOB~2}-z@YNL>T$L7y(xTi'
    b'K!`MRWT}^<<5JnPWsb#K~4~njT<zFNqqsZRfR$#QhWnNhK0@=!juDaRY)dZETm}m3F7p)Kg)b5zrW9)yGti=YNvF8JH@xuFw'
    b'2ZD5xm~IoI2&#q4ssszOdm!%i1Gl#8yxMXbk5}*{$Z~;LmdB&Zv{#bYK$|>?8KR6Syk@!z4GKJ5agOIkk$GC~F0H>o_Kwpf5'
    b'4GOcyK1z4?y~;9%F1^gfq9T|dDC_>1zi+L)Slm}t4T3@Gq{7=Ufr76Z}Rzy~Nfml~>E1r|4?GhExKa(3#F_P*-ad#g@*HaZr'
    b'HE_ETCl@Vn__To8H$SDTnSXu2#P&z=^S(vCGLW*+%N<(aU%d?ZsO3Kh48WuL+>*(3xa1&DGrfI4#@O+9<5$F}lv=)IR1)bo&'
    b';-6aO$X4fuGMSZP)d*41&{|rX1^_IWxaWEP(XNxehgXAS+}bBmtr@R0qQMA$0El7gL8=FDyv65`ksvd!M%3(7m~67@xbJUx{'
    b'd--0Sxkm4yz)MWKaMdQwjh>0yDv)a1bEB2pj0$*38oTx>mX5U3Pr1+YU~|BWV3HbcLQOY7+eI?+M)>Zxyk)TZik90*74OE?J'
    b'|(Ks^BzIo8ijrOaT3^z-Er9s@eg>Kqrj?-M~N5xL5pJZ`bp8y0u^0m+~*d;AoZVc_~hNBuMXmN(q>pG!hk}EQx`BfF?_rqn#'
    b'eL>J&RXQt|+fcqT*8Z(wi;*>Hltpj4=LagjCEwm{TCUlr$CV4tLhWDeGAz(!&KaztH&ck?UWJZSKIpI0ww@cS2amc8lSr+&y'
    b'+aJav6alw`d{gNZ>DPpn#=s+A)+ci#<TwMfD1~#++zbB_VH-}k<ULojrpSsk3C+t36J)tS7ivR#BBMJFhEwxIZilFROgV;dt'
    b'1TM;C>-($D>>xG(f3am7BIJqnwO5++Fm`9vX@n)C#fpZ?Vt_3v1MpA4ecT(;AJhf3Ol1%==m?N&)fC8$rV=cHo2BDkT}zX-E'
    b'K1+<{4U4t4S;+#;UeFnA{k1Id6qoIlDgvbI-q`okr@ll3pEEIz!a>dw_v*1-vN~pFmK_HGZVI3^@d`QK&CIKdji{5fQDQsdr'
    b'WvJwXV~|fTr2L(r>t1gI`?1;gHkL$t%7c%Jn;)iYq7DO)tw-1A${Poh(6if@?KN6cUaGh#{*&L)I3Ra)`X^=d6@GXnPb2RaD'
    b'MrdGp??linoX--Bjjr8t`~2jDm{(UUO&UIeKPK-gv~!^hCYF-l)1vXW{DieAgqRo%Rs1oVr0^#_;nQ}>Q-7<+EE8dDz1H54o'
    b'29Y9oEfBV&3fYb;3fx^7s6_LAglZg3<ls3BWn&1%6C0#p1PeVfNVzxvEg9YW)&<H4%;If39ldDKw{7fpv+6o)wwiFW_xEUxT'
    b'a^kq7H`g+sV>(~+&HJ3aH^4;WA^H*mP0!EcAf>ey8}JtSq9HIXd}u-EQPx0ya*Ny&XaR&=f`mtH1K<G=p;4oc=OOOSu#?`k>'
    b'<}_xRWWH)ES?Sc6<D7*1R3&BD{xw6fKbMwuBGB2IwV*l^>y!V?^Z|lBAw;e-K79oWJb7TRi?yV`ildi+N4WgfPvtIy<|j3U|'
    b'uOXdH`Ik;E&ZM%G99`^Z}`TF6Zi2off_>pkzh~ni3?o)=&pf*$sYGNL=q)=qtymq8gy8L6}2NL@?W8khO}Btco3cXT#ry#qH'
    b'N`F9@FARnXXU{%_QDP7i<IAn)fr;-s{lJw$!_?b8{}bolo1+b^D@cnE2&n^DyjjuaDFirzQi40V*D3Y_V3Ril1pAW(57c@Pw'
    b'dNnQLB6yO$IuDL5oh_wurQz1C|*GB;H@LvIz)KqG4gaXs&jOgmPi8Z*f`x9-edy0s$=SM^Zi0uNvVyN8Gyy`yj5@T}xn?g_x'
    b'N&tr_AcV2m{;eq}!IZ!yoYN_Wiz8B+mJG$Ib4t+CQ18t|)Jw<}%`JjRyS{({t1<)@7>)N3P0;!vEn*UlP3hx)uVeeYUH}#*0'
    b')?Z9Me+Rk(f7mX<f3t4b4<v4<f(%mg_L0kPr)pKJnT!`u2@~c1i?uFZviD3Nq%v#5RrhqM|oDB7<3E>sFZe4V^O#M^-?x?Ou'
    b'gm<$~6JM0)^ZvE9G|jbKDCy?gbn7f{hL9{}B!ABTXG?>c1yV9a})g7LZXAjFMoK1fwJvCBfJpGPZ||&F-TT8kNwfghnMaDxp'
    b'ycjY?=#LZcEImC&e!#zy%+RipeK?e&kP=CyA5mq$<c%hU0G`Q4VaAJi^CUlyJpw#3tUE%70G!?rq9rB)?`q)TYAQ0bu23^-='
    b'9#(~ZS>x{S1J&}R%D084V&HX>L#M5-MeAcFTq9?u<*L0|$r~$;d=7PH4;Xi{$L4D}xL72sgWQRGEdvCnW;0Gb8$ST;kdg7y2'
    b'Z}!BKDyaK8fdT@1m2}<H3y-cD&MqLwM2Uha8I>qhFlYl?!4p{v=5hEJ_r%jVJ@K^HJO3k^;(KnMZi%<h@=>Ta@!^vUx<nvW*'
    b'&1(9&nyW-r%C{sLcB7Vup#fP1~&)v*682g65nk*(Gc$}LtHB0d10Mlj&cT;rerCw(JZ!iZaZWi1QrNpip4i-+Dq!ZuYN~Ee7'
    b'Ef0kj?GQs~zV7bJR!84(zp3|9UxrJb*Q@4E$EL7%;^>GO}nWLP*4*$&j|n)u7V%_ryQJ&+C2hV9Ca#N@j^o#R|@*W1pld>(C'
    b'j4OSWkRogOOK4df*6nw6BrtZYGru`hn?iy!;q$G-TnFMjNcAN%6RzWA{(e(Z}M`{KvG_^~g3?28}!;(u6Q{IQpE`p8SUgN+;'
    b'~BcK}h-5IJAcCNdx612GnlUet~rC<;e9}yTau4YgRP$G&+NrSLcKd@!K3JEg6G4P(G;{X&*6AenhExBe;D*Ag?PY`L&Rg(l7'
    b'1H}&I&ju}H%lz0f|EFx3KlEp>O7e9pi_QBL+x;-Jr(vKWItpIk=Z0CQQ}NN_X+XPF#7u+e?5kg3KqUta9t<r6febu|=6(x?('
    b'y>?pLZ2xjx>YCrY-;J+Oq76w+uQ}SM|nUj1C<(GP0~e60!>7!_U~y;ooMv^OGxhg`d1Tt=zsqB@PBngD)R'
)
PREVIOUS_076_SHA256 = "86ce4ad210edcff0091b53bbfbcbc844ffff7ccfe3c2767a53bbb60ec0d9a139"
# Genuine toolchain-lock.json asset of the published GitHub release v0.7.7
# (tag 369f36777159dbfc775882584c415cdff17c7ba4), zlib-compressed and base85-encoded.
PREVIOUS_077_B85 = (
    b'c-rk<O>ZMPlD*fjX!zVxk-_h|H82hAVfNO*9u@;3NCwNAk|jZsU1bdFzwe`LmnB=0C0ES?J(FFi4=Xd7%*Wu1_m~XzKR^8P%hkGE'
    b'%MDNNWVN0y=2w6D<;q<B+7B$beCAJrPyUG?@xh#L`cGFkx3kT3ghTVqv~17qXRoBqrk}1i-_OT~Z90>ut8jy9n@XK*7K>TA=IMOA'
    b'ynnp9cjKDL`F^4(a>~b)C3~l<N;T-HT}k-dabc;>r^vyFkSjM&j-_eGmIMCF{%YIgx5s|1<ZdcoaNG6bc2#7zcV%&NGu>>T*r#UD'
    b'UeGSp+)4;8Msm>>iyPP0bSNRSeeUi`mW%atvsm5t>#sMP<@zrlKYp5Su5a@g4S)P&k*B==z25Nr;~rpRob=qz?cHRyD4!?Kk8ikf'
    b't454!S?6pe>*De3)kLR^ky<61?267NWGAMCTB?(lyw==aKK{<Is&N>Hr{Vf?Ei&5$LvC_!y1wiVz#y)fsRh-%siF8HF%;FbPec;P'
    b'NU%kWtu85DqNwDPC8x>TO7ZzocY|Sz$m9``(Y9x!<-Hlr7jqf${C@o9diH$fjcmB`hM&9j)NLI6@8AFU?XSQ6@mp`!iH-`;wd^pO'
    b'Vr|O7FgF7by-FOMa?TUrR3;>AwXd-RrE683M3?WkM7#g<U%&tUx8A7N&QLU-DI2YI4pPWCoeCne1w;t$Stw}lT8;n<Z6=Ko@;=AN'
    b'Rqr;6=Uv@TmW%0pvmS50ZiCNqLY&8%QgRhzNx=$>5lK;3%Ivb1l5tj4P1S}#H<_YG$Qw)(QM>JL7R$*@?qv4VxVPw~w!Z3yaSN6*'
    b'VklOf#h4Z=8*5n=t_@SDkhMOP5_Ap9mwpOeJ+}Srz(hqOjCpEOi&`5OT~irA3T2Ciz4lo*YR-6IVoSlDOP@{FXRg9eZGZdl*!mOU'
    b'OnRV9%Hnq3pFnH3cW|>3*$GdH5rEWOyhpcf)KL(ssu;?ydgo0x#iSt3D(zfxnQRTQIn_c|z~+JKR=C&nMkdSEqThV|%z1z1)tBjf'
    b'#H$-`M`d}xxn9giM%&$~!?&C3Z6NdJVXEy!XIV+@$9Oimmf2EPI6S|d&0fJeov$}Mo4xMBBULR{bvl22gMRy3r~Px>qE6SF)imGs'
    b'AGa-h`*rusZS*|^9}fQS&Y|AS<76xg{58LwZtkysJ$%N7*PpL;4*h-qCSNxz-nReu?;r1U<7xpA7{qzWW9;{%v^IV9X>Vb*nKmw)'
    b'1IJ#_Pj6vFV?EXwQ;g>0pEq0<>#q~7Cu*`C@jV*aY3n)uyvMXjG22KQBaInRRY~|KW^N}LTYX@Vreoa#CxocA<c-N8RnLL0UNrvg'
    b'<=w7c1U#m4k86o6**Rx8TLKLymu(`Dgk~*5wP_}=$VBp(5(bkr3N`$G^*FmJVhhQBmtJ%T0e!#REIzGxd42zbgRs-m$f+@YZO1{6'
    b'I8V)c216N*M+b@8oKs;og;R+n06&FR0hy1$go+4~fHGBc)TWuHf|#nz#e+dea6w}Tn2hNu1&tdFcA=_4*U2SkT7ZPHI8VhKl+vm|'
    b';BW)iay~g250IQ5jph2jES8^sY#<&R8JV#e+v92YAmrKST*#Hulq<1uHCcIGp`u8dO31kgQXO=THmlGmSr^&bK+a%hB)&ZUg9{2M'
    b'o1`jfg-k*!Xt9kWvscp9U~Q!^5*Si@L%IXz&`Abk<yf7Be2c(Yh>tSZcy<3%fS)|H^@#ru5|VD2nGzxRW6oY@>pB@!Q!xotEQtM3'
    b'AWSeqU8RX}F4P41Cd44Ibn$?g0N9gODT0<D)JxSMMGv_F#cpEDos66WM12+zAS8=7%|S<MA1%ud56FF4@@g%s9~_IPW-tuu(n%1Y'
    b'*)-H-g6zqmI<iF<=ujOECID%Ky9%*}Obr3qfr>p100HREba@icA(&Vi)VD6U6$Bl$r?Y4+I1(F;w1RUrv`%#vE=hs!Fa>=A=CtEu'
    b'4rBfn>D>S0%jQSXMiV^)Uk<kSTuT9if?l#|ut+tzR<vjrLT!-?M7Sv_MCYhgi}`O$#FS86T!10DnB)T>)usT$g47$4cG*L}`j(-Z'
    b'BL*=@6rc~;+hG<5*A@t-B6!i_-paVI@&0h6cjpN>48ZhGIzd4(emW-N%8aKsqb^++D`>sZ4H`Xq?vwgltVZ25%kfj6)ZJ)3{WL#z'
    b'(sD7Imiy6mMd1D%CAr_scLlk7<w329>3lccGyQ|q9HizTHQysOueJWMK|li|HP-%e#y6!w%LsBCRWZ4Fmkg+#p)(7GK+4<JG87K5'
    b'uC5=fjI?KT$-YE?G1l2ra|)RwWGki=1Uv)AqEcz>jjf6?0L4}*>^!>B*I}Tpl&X+YwVuTK0fIr+53+uc^@FS*Wc`1Rtbc*`Eu`sU'
    b'HUBZh9~(hpb#yVy<0%0FYnu>I${}WbLehhVvmSB={0?;3Rm5~uG5N}z*+cpXMgzoiIjJZJpj?_O9!w_ez+=F&Kred2kVnG;D$~;6'
    b'NeJc^wbDhX0_oKt{6=E!5d2gtwVcito6&N$xSMY8^6RP7p3KI@e&*1H2kp$4#p<&R3+IEI8Qjd^W(GGixS7Gt3~pv{GlQEM+|1x+'
    b'&UG_icvG%HL?^w>qtp1wR_4{Fr{#<{ZLzv}x!LJv$(w1O&Ze9D$%a2|cMQJFGP~Q}aPWFM--ghuV-I__CIzR+Q)9auxprR{-LE&&'
    b'JM*~h>-FZhhwJvcn|Uo0`6}gh!+9o?mEftScQV04T<_g&tnK(wpO2VV<=WeAe1Al4{rGTFKWDc~FB{(pcjT%7K2f$dQjj>wWL=Ok'
    b'3;E>O)Z!AjK-Cgb--^e^*aXI@NQ2f<*uBg2W;v7oTJLFt*;Ai)PkP!UH=E`al)&rf#DS0a{rn)~dXJw^wekEo0Zf&ly+BE}YKttK'
    b'nrjuw*y9nbV#ouP$uy_~?%qV<SAjS5H9|ee-Z*Y5Zm_?PFev-_j29ESMN^H<1TChBa8r+5WN^^d+#r;jh|*1x4G<2%INMfDfU4-W'
    b'30$+=hdY_yO&(*f)7#6*a`g(}@1L22ANIiba9}p>XT=_2ufw))xqh*uurA7hwS-q=y1nw_<H>v7dWH@81~Qh5G*fdhNJAE!*K9Sg'
    b'@DyrQNH|F~4~1P}9pUJqe&H^lw`$Bg?s0dq<I{9=X76@4RKMsNbU3t}LLy)dIjO8_MM87%L}V1`8vT*TDpJlco=mI_q))d(5|!46'
    b'yLQd%>ofbdJ@rWERMZ5c+fwXn4h@dFrdW%KiW^js1%woktP4U5MhxmeAdeCYPDEBYg4_4is<TJ;_U`D&S`8%@a%MPGV|1qCI9Mpd'
    b'(sYS1Gfp*w;q=xpj(M$PfnroOtFC>nPH_M6wW=$g&ljK~sUrm5tL3g^YGO}Gd~afcCPsZh;7vKP^V}|IF1i+<611xW??6rz0@J`M'
    b'!>18TU}vlk*;TFk&S_XXcpCWnYG_X??I-HJ43AFjBma_*8eD47hzaRyAHK^w+jm@N+=ODb@Rr6W5)h^;wlCBWk!#IC;{@*y2MBLA'
    b'tMxlk?U#<okM-M%cn8knZD6*n;j%JUgtIAZ;R{+{;y}dvX5qJB!pQf<2tWxYrlt^8#i(=^oDaP^iKp*|oM0jwH+T+{`T}693W-Fd'
    b'_y&oL9y)6XQx4QsVVQifu%g)~nA5{}mf5s?ejlFOOGj~R$8-Ul;#+E%WyY5XU2k1ZUGnQt`#Nb~*l?j`?GZ9!D<l9shI6KDSMzf4'
    b'XTiDc)JZfQ)I^2)0DV%2D}lo#H=jFExzaVYik2vA1$yf|CYs<cF}X}PD~Hki#~O67ElGMGq|eun@BsdzIIT9OrX40)j+K;x9*6<l'
    b'mTfUGtqppBl5?pc%T;i3LpTH4MwPQu`?B{aun)aDiEMN%6kX~@I4dK{hU~?2rjSz%#<A*kNkQoVV`tGt1rt)73ve1@%Uj5f)=MeV'
    b'_E@m6{!ySO`^}9=ksGJ6z5w|Yqaw&Fq-iYzOA0x`eZ@bu%8{+k4QVnf#i|iTMZ;@pZ5jx$VB(&K{8PV9Vh>b<WZc>(QLP!TG)99l'
    b'_yHt_sRyebyz#xB1U3?4#?^?NoeGmpRvpIvhF72K;>&zA-2j#M0shp+WV(T{?9qKua3|1P&IPHWiA(4zk+%*OwWd(C3aZ9l5kxlo'
    b'hHy79wuzxdFs&_;AfFrDZ^U+}$YPyet<f%niK_}uBeWS%W@iHAcLg_dL{`-fBnCNY6yyf}ipCwmx8AO1?}W8q+L!V#;^1hN>TxMf'
    b'`(AsPT1g3<oHPOzrYwnpe}E@Tn4?`Dwdxc*JW}!?j(Da*&~I>X2-$D~UT`YZtGLLTYFi*`kgtk!E$E-5hF}iXYtTkw5OPFb1G@PL'
    b'ntKJF??d&H0>6JzW!anPKG#DYS;0gYmgua;?Q^gYFwPgqu>fp|st%y5zKE|3F-&L+!HBg8XY|`yCr1SO{iklV-$}bqSC42+>LLPw'
    b'%Sb}LR!glCq#`7H)etuDJAsQb+4}yfGdq|K&|hrX20)*zuRYV8$FbX9on}}vTC8ZeEC$(<G9dp1-p9RR{UKc-%T$IigO7l?R!u?N'
    b'Xez-Hv{^cg>PnidWM2A~=XU|S(*WYtgp066MlzHb^DKFaC3VN?bwK`xA~P167j6zjfGJpexFV+eJD^fRFQPU2%z*8^dc!gFg518K'
    b'?g?sJff{n5>@nft)Vfa-1DR&~O26UW8~n!=8cr*5$0Bw$E!Xb^6<3b58($Ww1_sAU!+67XLTfci6cUaGm?5h|FFh_Q<q$cB{?>?+'
    b'his2Rp$ewzS!h1=>Li-v`+LxAtQ2Px<^X^b6FnIdfFeX~0K+y@85qMC$0&W7$V#dqC^{CY%esEI2<R90><=yD$L<~5Fm_<J8dDz5'
    b'H54o29W<=C{`RZ60ILu61BdyrD<XI2CK2-yA#HTuHNhdCE4sEFJxvL*o7oZ>3Ko)A!y_P7Ldz0vPOc(!@iVCuYb!_qq@|ePpv@o|'
    b'5fg`jUSG>>hUt9GH}3;`r-6~iL-ZvC8lNA>K}u^aB2~dj_ScOF5v?rbykigXlUwALAPZpR5-falAY=_fgh!1&p2xV`j-5o;vcr%G'
    b'tBOgZV)1N{*r58vVUS@DwSuNq1`K7asx}n|(;>kcsmIaX+%FI8MLG-D?WG`DM8+kmz?B$E%f*3FZPKMLz`$^#zhney88DU{JqRvV'
    b'=*Q|3W$M&dpcTZOtGRlwP8(krkTRnLO$ioTYq$fr>;_yF0@p(b^p)dOkqwa5V9ensB9v`0h+4%5R>k(dv*B;k`R&*5F9@FBRnSm$'
    b'{%=%tPLF@yAns><#7Sv8c^vie_fID@(c$~YZ@+ks;$ft<ZbnsCI8sbxDSF?)Gt^mzDtM;bRgL_a!9c~8{*@gpF{z7Rf`Z(F%Qbf='
    b'3A2{raw-f*|N00p9{wrdlA1~lj*wvboDp3eH?amcc7LL6b<ZPW?D-?20?c*+VKH28X<l_qyu_GX|E3URgA$-2O8>r@X1$9EDVP$p'
    b'goBZY;o=b~O-qL3)Hx-1X}I@hBJ!nh(+opJ#q|XY^eU4{P&D3~5aIP9TErw8iqePuUWfL3y&^131PTWki{kn7qwj~&$wlL!=9m!o'
    b'+`rAKC|DVW@f6Gw*u%cG?TXbEN)Va^^cIkU5#$#S7Dgl>?vb9ACx#pY11hB*+*s5tg;;Fx-NXBUbWPx|Kq0rvO1Z879QJ|@d%=di'
    b'U_-(Be?-ChAX5jK`tK=IhZ2yX1Z1!TgC!U&!C(mnOE8p&4CNt1vHReJ1}8K)p}`3aPH1pKgA*E@(BOmyCp0*rp-}!$RVcqBd;L?Y'
    b'IaV$I`snF;c{*G#zumI-lgj01i^8-0l6X3=BtArM*j9(E)T)G#bO|jMDxEZ%fyQjsILNtRo$(gFCo&iwX$}&nx&Mcfcp9%4FUk~8'
    b')Wp}~nhq5bH9#2GT#)xW{b$H1xDOpY1hZI?>@a6?uZ_1E`XD3~Sq1x6O?=eq&6;>p1$jRwNI-C}lJ0wY;?XtxUL7HtC{ZvaBNK%R'
    b'1#Qq*=tS0nc^v-5HSu&#O+4+?&i{;}_#T_5OX4lOd=%<MeE1|oE)j%Pw#FOeGfRS@Qzbx5VZ1Vwup#fPhBgQF*680~65soFq9EQ`'
    b'hPhPW^TIl#JIWdKG$l)cjb^dEa@!&DV6Y%CQ!Ktw(_T{7ef0+l;(N~?I<mgKIa+ZZFh_mV?4VvN^{<zc{(pQc89jr(RV@ZgagT^B'
    b'8jcVaF=#TRt#UP}^y4-0&-8P=E*>h`cx1^ev8h<0*>voaRAn8yVsObet>Du`g}Q;A<b-TS%3@Zwpu$iWKh(t!b@4-8{7@G^)Wr{V'
    b'@k3qwP!~Vc#SeAyLtXq(7eCa+4|VZBtuFr1OF4burQF^|j*}yx8u#59stb0m+piL|xdxM2_rN6(9dtp&z=&}*Ls~!*QA|o2jGg+4'
    b'CG%BC5CM)uswABU;Aom?NCIxjHN!Bw3Nwvh(wwU%2?!d=4(ZPZEknutP%{6gEScZOvu7pwx{>+%{f_OSnaOiA@DQB^FTlBB*6CC{'
    b')J|}bvx=B$Fr9t%3+|}oprM1|g<z1u2hlui!B9FDD`4m|O+@e2Nt{hB-J6LLXmFdmVfIK57|TGVMpu(`(~_w6Q0?E-n!3>F`<D>h'
    b'`S@28eCWTwefU4a(JG<'
)
PREVIOUS_077_SHA256 = "cbca3ecb85d6f0ac236e0471afa4f25cf7a2cba9b84e53f731ed49130bfc1d90"
# Genuine toolchain-lock.json asset of the published GitHub release v0.7.8
# (tag 9b4648a85b11f367e6caaed25c2f8fef63c8e400), zlib-compressed and base85-encoded.
PREVIOUS_078_B85 = (
    b'c-rk<%Wh*ilHJ!=6ud4e$>6(p1#|(k=-Cx8i$OyOlEL)tlqEruGt+3)zt5p;rzKmmC1-X6)pIM658nqbZ#+(%LornU{ORYPuQugc'
    b'Zg}=t)|+9uxcbY_SLW)MeqzPt6MqyO`6qtFfd$|6pRR6h=i6a|Q;Y3TcGvc+*V5+0$LsC4>v6CRb9uZA4;b1Yb+%nD=jED*#dLM|'
    b'aCe`^HIwuGLQU1^T6|S8vZJW1FGd%iSeIOsX{r>8rCOJ(HYKHii*vwL4To*H+70=~!@Sn=d5|x7>}GkpF0wznvb?z&`h2faw%$gL'
    b'E^FP458?~6RC0w{Y|^|bQLIu=(_PDIxf!<0^<BUJdb?e1{_^3&$6<SYo2MA~!|%&H@aDIA!;23G2Akrdr*UpS&*sbWY4-H`t$7uy'
    b't5ltK!I22nQb}>)5-KHSU1L=YCAJzCX)!vJvktCXAm_u^-*c;)hG~3s*OzON`MxpaCQGfb)3fQ2QY1=SJd0eU<k=}_L#m1>N-e4;'
    b't>A*@i7iFvBx*LkF|`Wc(bKE$2gA-Hvj>Yzb~Br-?#yJdT*!nMchfJ|^QSv+WXqMe{4}k{Y2)O7|MvT@fBp6MU;D6*2{vlYsSGz('
    b'A2Y+5PW$AXO;#~m6-Y-hPD^kqG7Ox2bX<vxa^D__asTJPe*5ijeNeBRp=dl)Hd^Z(q!8{;MWxz8fnlO56ts6O$3X0BOxk4UeMSIR'
    b'y+0`4cYQZoEr-Q+Gu?jO1z(g@9U<;q%o0_F`3%RDsY<RjYoo<-7Hea!rWVIsFcFy6W@k-R`{QqytJz#W%lvV0Z!t@4ebvnu36`=l'
    b'CRUxrm=-G=YY|Lb5#+j%wLX**bPdXvehFPYjQz)vMD@7IiB1&B)L^J`H*HSM6p?Hi7gs|S*J9AQ2?c~o!mDwP$Tl$#k^0la=#PLi'
    b'>wz*W%iBeN15N(m<aRBx7oMp~(Y3KDHCy;aQGy+9g3I8J=Gc%RK>#2WR6=&!enhuON@rW|;p=LRXAL(pTdkM<;hQJS`zx=%42ub`'
    b'Z@it9)!p`bxtJJj_fv;&x7WKs=Iwo|?L}u<OYP@)KD(CrO4c~NxSh{mm~~iewmhG|oWcWCE!TBeynH}^e62%2jz`pCvt1AQw*R;r'
    b';g4VTuiQo7eemJr|L&dY!#pHoS>mt7?XbPO`sMf)Ti$%S+B^04!-ss`u6Z~9-@hH+o5s}=MqmKvC9iQfkJ8%k;%FaXy&VvA+au?m'
    b'!A~DyLQ_4}@F~3c@aGMe<>u>5>zSJEJbnN}dt>e8fJfS-m~A8tPiNt(O2R)YGEJFas}EcQvR1diNmpwvd1EpV)N`P#XM_Lo{ApLu'
    b'0v@Scz4H=TvUARGwnQY!Wt+(239Ng?Xqw3@GLd|TyJS)n)H0zLud`nwb|yKT(z6L6pzl`O<;OLzuJ69n340?=oSNd-&JTLRc`)yB'
    b'h5}TgY}RUXPN?9fa4L}m#!sPDn9Kt<4FR4!tYZMRQJV%v5d=VLE_Mc?#03o(Fc|}HCk$@j>_SzisFDK?wNO<;Weh6jpp;fc6mbLA'
    b'a(>kr_a=GW8>`J-S*|{QpCcXynV6}W+S6tDsL8X>xqv5?rd)}QtI5jinrbF#DyhT>QVsl%HmlGmSr^&bK+YgD5?>zw!36~?o1`jf'
    b'#Z^cJRLF+9!d?kE5Vuweqkxs58p<7P?oi9%E63_plkY5Wmc=I-XuQ7rA%>sbkM&^x?*t^>GBYJY@W-4zik$0U0Oo)sP_ZEPLjf^?'
    b'hY*#pi*u;UVyu9_f!|&15EEeb&H*D}Nk?6(1}J*ajgpj!Eq5?-5)k!S0DwM<H_e5Di=t)uZin2J6|Xn4{!U*!4g)u+OOqf_u-bxV'
    b'g862Ucd|tnBVcI;2|ya*u0pIKQ$s*@L&aVOU;)J`U0wuq2qr@ANYD^G8iWpH2mD`kJ}WjFX$9A63;yM7uB?D}NI{=qbNKlUo4*A*'
    b'cmMdZ{a$Nhh+cs&H@5d&ApjYcOdy#$=bBtATA-G|{UaBUaLB>{EdmW<k^i<tqy!X{3luL0`2dqbXu^gCr8lDNvX`!LKx$ir6N5y7'
    b'^}#2*nZ@M{fYY@GFIwDN75AmRe>yR{^9URqFnpE{P+*K7Pm#DX=iz43sq1nLt~a^CpeL_=WS`6Rq>E-bed!~+n{0-Ui&Gb^mh++9'
    b'O?E2+Ct2pbaG!ixu0OT;^2<4d^KhVVM05Ynqm&d`|9LoA8yFes$Vf*<`W{Alt@Zag0Rv3bRQt;dgDDM^M^FN(ipkBpWKaPZbhJ<i'
    b'q`Yk{g9yRa)%BB=Q5}sg*_Y@qwsrQ@oI-&K*@`Iz0nadFQK>Zc##Y5}K(SQ{JCA87a37E`r79R#t*_ep-UK82AKCxN{zvvdvj6`-'
    b'?Ejg)Z$V9$>&5q3{9zCjR!0}3Jl+x}U~LluN;$-=PbhleaMpv)0N-I9b`>!lRZPAzXZE0e0&f6#E(ewVAzv=d6%Qm6cEB;%vVbpo'
    b'g3F^}0hDR!A6*D?i(2U<Q~~sA5PqYub`$(i#kCsd%k5;fUVa{SPx<Aw%O1tX#d_x0jYs87mrOFQua9bGR5PQR8P&|FW=1tLs+m#E'
    b'jA~|7GozY0SIvCkZMg;zy{cs%l*SL1GB5T<t>(OK%k|CkJyAC+-VS+~58J!hmOt(`7Cx^s`@7?C@_Jb8Lg>Z0`>kEGf=lFau>JjB'
    b'`yUtGZMM=U^RPSY<sP~F`wpj@c_TCVD&=;|c`mcH;H`$wGQ&$;A3SZU?eu}4Png%`+S^@xe?V>haDP$1W`9c02j2^K)T#hHQMNWx'
    b'pg757T~IL#`Q*57C``ZtRZ9S%=DzvRCLm7V)@dDu{ih5!tGV<~{~q_DJ<fUmqQ|{-^C7Rn1YW);PJF=crx%&lJN*3G7*DSgfK(aW'
    b'3y@^1wy46XxmHn(Jzl{o20c)jOanXMu1yqv6=*|WBiMr+_;FkDfWz&ELD`pAJWJ>nO*J+XxR@fsLp^Gd!AV<l15s`wN;gS1fH=U$'
    b'*|ur|SVfmjz?%Ize3r%M*+cAgczd2KS1%0w?U*@wum{FZN3!v-D)tC_8Mb|A_Op$Lby<$ACA{$I?#>Sn7avUP$!w@Mps`$}nVN$^'
    b'8M45<W~+gOr%<ax!AYulFzgEH2t^O}3v~g$Rb$>$kNb-qABXLkv)kWy{cLLB;ox!#g@85aq_V0N3C%$hkx_ta%ts=tNI64zGO;$G'
    b'K3xh)R9YXO+BI*k&z#%t(i4+YQ4@r2OR=vxG$`ttVl5^rZeT?gCZvF3T@YFjVqgaXdX!jjA*#v=yM0@&I@`OqpHF($YA~^oGee;o'
    b'qcau9!Gal<rb~pFajF@((_6zh=e3Rnj8WCBI`_GH1^Z90RbBC7u>=%JognaDEO(t^69-J<+YmDhG3g5eZ_<gq_jW;Z>8%PWfx9~3'
    b'4(LQ7APuB4bQ-Y)cE<XUUDdj8u!gjQrh%@nh7PFGVWB>#@R-!0<)7nGgGvn=F(G~J!*_aTeFV_sAr!NPwlqGG05DateW8YkTx$*-'
    b'CwPB6KzO@dZ{BIue(Qw%RKLxL_sm(m4a}A`R95DSa5jZ4bV2J&9Ef<|Ec6yc82P>!0aF5rsVPKNF)E#9&ih%tYERz<IYC4=ZqOVi'
    b'^##CI6$*(+@eLFiGj!GvQV!5nA(?!!kfPZqh|}ZtEc2m!dY?Uaw@%{JPU!-3if^eQ%Zx7(yxzK;I_1})_I1*}u;D_>+9PDdR!{(F'
    b'4ChSQt>)$6&obw3Qm<OmflXAf55OmNb0uJy<mPh+DpxwER?!k=tpINw$3zqKC6dc@v2xs+|JVQycAZP_GwIX)6TE=GC{C-5scDBq'
    b'%dwJD-~%xL+p;YNqP2k!P;xFcRJjT)ZU|?Xwo&Em)FJIXY1sQ&y=vL$SSY&Gg>Y6zlnvR7=S(4|7>r|OwJSmC0AXh_MFkO3oC{DI'
    b'^4KVK+Om_)O3Kh4`WiOhYv|eGa1&DGrfI4#uzZS95$F}lv=)IR1)bo&;-6aO$X4fuGMSZP)d*hE&{|rX1^_Hb-198|IImZ2532^r'
    b'c(hNVS~Fg0c!S~m01!j!L8=FDyv1?INRSy<BWiXkOuZB7xb1Iv{i!a$EGEMiR(YSnAIF#tTM)}0-4_LS0=(s1P%4_ZgsBpF>mX5U'
    b'3Pr1+YV3_eWV3GwcLQOY7+eHtZBYdI+~9sAwnIe~>-cJob{R-qRd5=i%`jzlCV+ldU^7QlRqX&`pp!;{Zs4zI+zI>E+x7gNX6?83'
    b'rTmL9I9jE8T=pI`1c*(oqy$V(8i5K?mc&3mK$9ipXs1W5I>ipJlsteVp2-mO8yFlyHk@EDC>83>USv(REf6)(SH-y&%uiB7FbC^3'
    b'U?VXAIijw?y7`1P5BfmgXVpvk0RKe|Xm48gscrHE|LT%cas~N|0@|mGS2^|-N(-NQg(_^pdMy|-gCk^k9^imjh((KvC-}nZ?qiqQ'
    b'?}XjQyC*aybrAqSWh5bAtKD^QGJ&#J4Ppbm6Sydo@m7eN>>xJqj<IDMBIJqnwO5++Fm^Yq*AbR_<D+P(EC$$;G64Ss+{d#a{Xtzo'
    b'%V76bp(8-9RZ}20no6()ZkCQ)buCTSvM7CL^t%kZHvr<*go|v8iq!jdk!Q(MEU7C_uLJ5g7@4u)yijuh0;FIqy;IZ0{uxjy0eK61'
    b'oEflvR&OW<2|Z;12n4pR01dfN_DFarwXV~|fTr2L(r>uW2LEvdhto=&lM}Wb%Jn;qiaRITO)ra71A$|u!QYUb;95-*g@m&KV#un{'
    b'5Vb|693sciKQ*G{LEB>o0#P}iWzG9py=qPJ{d3T4tRTq~asY-C6FnIdU`3GH0EBI(GHeW89HaDQA}gtepy*VjuIlF9B%t5it3SAm'
    b'pSpK!!`L&k)kt|L*HEm8ci^z%`lnyb1xS6cA1KWGT@kq}H;KqcgtXCp*93=nF6r7$^mRyxUCfrqV6dRP8X5tm5?r=7$&;%HUHnWc'
    b'#o7uR#I_U@9Jm=MBVyvXp*PnupCg^G`R0Ab-Wy<|@e+Lrfu`rjagfqliw$^-c+n7;7B;k?^Nu~pPi~Q00xf`$OOWu<0gyES5gIl6'
    b'cpl>JCibdzEjzeOSXCsAip8@5zXIzM2PZ=wYK5|;3=qm#Rc$H`qC<i;QcqiVd$&5W7wIg!?rsIhA~M1yt1=~q(lTnlu{P<_7hoVb'
    b'F<&yGBQUQN5C8yNtRMr`CCb#HuMpUTJC}3yS-mcNT|mi<5;P@9Y^|XVpt2k6st~x|wa{0NQ$;mERf8~xo`_(!#UN@GA6XSU_-cp0'
    b'4U5~a-##FC`mBP+-t_;V-gJ8S^9FH0?;a<m?d-wp({D#-G}GbR;kQ3{j^ZJt`?sB_>Iz4Si7Z9$8*qj?%1{N)bh)ZSC(PW6D+!dA'
    b'B_?(8hoAtr;Bw7fNkXh;sGJJH(Z6K^h=+d)u%xC^gCi7}o-?AssGC@W2fIJfwz?;e7<;})RDjqn04#>eEzPTL6E86)*S}B%)u4Z~'
    b'i76n2v03k8LJ6h>F5#R`F<k7C(zIkKPMuSNmWFz7CZb*nH_a`ANV~p(fmvlT35>>j6C$)eNQ;<6WAFO7-|N_ZuNQ!YM4)gKu_&IO'
    b'AALWJPA(b;HphgxN1Qt7QAio+Z!O3Y$iu$0?TXbEOc0y|@D@;l5#$#;3myrGdz5G8i9yGJfJ$ixH5PSCAr>1vQm^@da!tUmKq0rv'
    b'O1Yi>9QT5ad%?!NU}InV*w;R?*^$lur?c6yQ)KKE8I{AR97g3ZDu+=yj9nyS7s=QYKPsV735`l<R6?T?8kNwfghnMaDxpycjY??j'
    b'r~gy+)9=w<|5$2HHPyd7`+8eF9dE1O?QHu&UG?*2;rU_bJe}7$AEGyGt3y?4RYFL*gcb{x4jRpXV>WAg`$4eIcnjSV83>Ou2a40&'
    b'zoB!UrkmxnZpK$y=WB6IhYE@sK#XfHsQVrMGiVglhmIbES*%EQ$eG+*=xqi+2uVd&!M@cxAGLb3b)Hl~-OmXW5ZJ4v>z-bCbj>h!'
    b'0XZg06imseM4^H~8_X3vk+mR?!@sz7p3Z5Vr@a>YAJIGCWApXSc?&Hcg?g_aj^xz;Ut1oM!+3*wW=Y^WRRYKq{FT9k4S8oZxH+J='
    b'M*sfK`98N-`sSTwh)V@LFRU}BqnyD^Q?eA;XcpTWyd5GB0t*B)#o`+^?Im^ISHGigzR&D_BAeTrla1*CIqIWk2liU2e+!*J9$+?@'
    b'8ThSgF(Ab~BC=>GLP*4*$&j|n)u7V%x6VJo&*}Dguw>&=C9}k)Vg+Z@u_vj@I&{Y1l5JW+r-ur513AeF)r^!yR<@wR*gikD&yVf%'
    b'WBdHrK0mh4kL~kg`~28GKeo@0?ek;%{MbG}w$G34^FOS8{@90d`pAcJ2OBwF^?+*JcW0<h*tzb$anNQUac12Emx6&ye1v1fxSByN'
    b'K#3?OB@Mz({lL!pDkO*i$01dcjss9MO#rkIamh8q5W5PQMi6PvRg(l711OC0XM>ipvwrNX|5J9>AKJ55CHcCQ#peBr?S7cq(=gBw'
    b'9R)A2b3@kYRD85}8_+Ekk!cW}ef10KsN|r*gQ0~Wkbwu$+;729Iu<KH=rct`pVg~&HnntZCQ87;ZSI2EqddTufl7_8Ch4LjQSG7H'
    b'zs@yvqS5y+A-MDDZ!q|&|Ni5r{{!Z`Mos'
)
PREVIOUS_078_SHA256 = "55f118dbfe0f96da49e7e74d619eb6df417a31469240603561931207c387a596"
PREVIOUS_RECEIPTS = {
    "0.7.1": (PREVIOUS_071_B85, PREVIOUS_071_SHA256),
    "0.7.6": (PREVIOUS_076_B85, PREVIOUS_076_SHA256),
    "0.7.7": (PREVIOUS_077_B85, PREVIOUS_077_SHA256),
}



@pytest.fixture(params=sorted(PREVIOUS_RECEIPTS))
def previous_bytes(request: pytest.FixtureRequest) -> bytes:
    encoded, expected = PREVIOUS_RECEIPTS[request.param]
    content = zlib.decompress(base64.b85decode(encoded))
    assert hashlib.sha256(content).hexdigest() == expected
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


def test_genuine_published_receipt_is_data_not_a_current_runtime_contract(upgrade):
    if hashlib.sha256(upgrade.previous_bytes).hexdigest() == PREVIOUS_071_SHA256:
        # The 0.7.1 matrix predates the current profile contract; it is admitted as data only.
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
    assert environment["AGENTIC_VERIFIED_REPO_LOCK_SHA256"] == hashlib.sha256(upgrade.previous_bytes).hexdigest()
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
    major, minor, patch = (int(p) for p in json.loads(previous_bytes)["package"]["version"].split("."))
    # 'patch + 4' is chosen so that e.g. 0.7.6 -> 0.7.10 is newer numerically but older as a string.
    for version in (f"{major}.{minor}.{patch + 1}", f"{major}.{minor}.{patch + 4}",
                    f"{major}.{minor + 3}.0", f"{major + 1}.0.0"):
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


# --- Published 0.7.7 receipt admission (task 0091) ----------------------------
# The parametrized upgrade fixture also runs on the genuine 0.7.7 receipt now
# that the package is 0.7.8. These focused tests pin its admission and ordering.


def _published_077_bytes() -> bytes:
    content = zlib.decompress(base64.b85decode(PREVIOUS_077_B85))
    assert hashlib.sha256(content).hexdigest() == PREVIOUS_077_SHA256
    return content


def test_published_077_receipt_is_canonical_admitted_release_data(tmp_path):
    content = _published_077_bytes()
    provenance = toolchain._load_lock_provenance(content)
    assert provenance["package"]["version"] == "0.7.7"
    assert provenance["package"]["reviewed_source"]["commit"] == (
        "369f36777159dbfc775882584c415cdff17c7ba4"
    )
    assert PREVIOUS_077_SHA256 in toolchain._PUBLISHED_PREVIOUS_RECEIPTS
    root = tmp_path / "previous-release"
    root.mkdir(mode=0o700)
    lock = root / "toolchain-lock.json"
    lock.write_bytes(content)
    admitted, _, _ = toolchain._previous_release_receipt(root, lock)
    assert admitted == content


def test_tampered_077_receipt_is_not_admitted(tmp_path):
    content = bytearray(_published_077_bytes())
    content[content.index(b"0.7.7")] ^= 0x01
    root = tmp_path / "previous-release"
    root.mkdir(mode=0o700)
    lock = root / "toolchain-lock.json"
    lock.write_bytes(bytes(content))
    with pytest.raises(toolchain.VerificationError, match="not an admitted published receipt"):
        toolchain._previous_release_receipt(root, lock)


def test_077_receipt_upgrades_only_to_a_newer_release():
    content = _published_077_bytes()
    toolchain._require_newer_release(content, {"package": {"version": "0.7.8"}})
    for version in ("0.7.7", "0.7.6"):
        with pytest.raises(toolchain.VerificationError, match="newer"):
            toolchain._require_newer_release(content, {"package": {"version": version}})


# --- Published 0.7.8 receipt admission (task 0120) ----------------------------
# The parametrized upgrade fixture above targets the current package lock, which
# becomes newer than 0.7.8 only with the 0.7.9 version bump. Until then these
# focused tests exercise the admission and ordering gates on the genuine bytes.


def _published_078_bytes() -> bytes:
    content = zlib.decompress(base64.b85decode(PREVIOUS_078_B85))
    assert hashlib.sha256(content).hexdigest() == PREVIOUS_078_SHA256
    return content


def test_published_078_receipt_is_canonical_admitted_release_data(tmp_path):
    content = _published_078_bytes()
    provenance = toolchain._load_lock_provenance(content)
    assert provenance["package"]["version"] == "0.7.8"
    assert provenance["package"]["reviewed_source"]["commit"] == (
        "9b4648a85b11f367e6caaed25c2f8fef63c8e400"
    )
    assert PREVIOUS_078_SHA256 in toolchain._PUBLISHED_PREVIOUS_RECEIPTS
    root = tmp_path / "previous-release"
    root.mkdir(mode=0o700)
    lock = root / "toolchain-lock.json"
    lock.write_bytes(content)
    admitted, _, _ = toolchain._previous_release_receipt(root, lock)
    assert admitted == content


def test_tampered_078_receipt_is_not_admitted(tmp_path):
    content = bytearray(_published_078_bytes())
    content[content.index(b"0.7.8")] ^= 0x01
    root = tmp_path / "previous-release"
    root.mkdir(mode=0o700)
    lock = root / "toolchain-lock.json"
    lock.write_bytes(bytes(content))
    with pytest.raises(toolchain.VerificationError, match="not an admitted published receipt"):
        toolchain._previous_release_receipt(root, lock)


def test_078_receipt_upgrades_only_to_a_newer_release():
    content = _published_078_bytes()
    toolchain._require_newer_release(content, {"package": {"version": "0.7.9"}})
    for version in ("0.7.8", "0.7.7"):
        with pytest.raises(toolchain.VerificationError, match="newer"):
            toolchain._require_newer_release(content, {"package": {"version": version}})
